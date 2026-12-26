from dataclasses import replace
from datetime import timedelta

import pytest
import test_telegram_e2e
from test_telegram_e2e import OWNER, buttons, card, records, transaction

from app.application.review_queries import RECEIPT_REVISION_ACK_ACTION, RECEIPT_REVISION_ACTION
from app.infrastructure.db.models import (
    allocation_plans,
    audit_log,
    envelope_period_state,
    ledger_entries,
    raw_transactions,
    telegram_callbacks,
    telegram_messages,
)

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime


async def test_applied_income_revision_is_reviewed_without_changing_ledger(database, runtime):
    app, transport, gateway, driver = runtime
    receipt = transaction("revision-receipt", app.today(), 8_000_000, incoming=True)
    gateway.items = [receipt]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    receipt_message, receipt_buttons = card(transport, "Поступление · +80 000 ₽")
    confirm_income = next(
        b.callback for b in buttons(receipt_buttons) if b.label == "Доход → Водопад"
    )
    await driver.callback(OWNER, receipt_message, confirm_income)
    picker, source_buttons = card(transport, "Источник дохода")
    other_income = next(b.callback for b in buttons(source_buttons) if b.label == "Другой доход")
    await driver.callback(OWNER, picker, other_income)
    await app.dispatch_pending()
    plan_message, plan_buttons = card(transport, "ПОСТУПЛЕНИЕ · +80 000 ₽")
    apply_plan = next(
        b.callback for b in buttons(plan_buttons) if b.label == "✓ Перевёл и применил"
    )
    await driver.callback(OWNER, plan_message, apply_plan)
    plan = (await records(database, allocation_plans))[0]
    assert plan["status"] == "applied"
    raw_id = (await records(database, raw_transactions, zenmoney_tx_id=receipt.external_id))[0][
        "id"
    ]
    ledger_before = await records(database, ledger_entries)
    states_before = await records(database, envelope_period_state)
    assert ledger_before

    gateway.items = []
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    raw = (await records(database, raw_transactions, id=raw_id))[0]
    assert raw["missing_in_latest_sync"]
    assert not await records(database, audit_log, action=RECEIPT_REVISION_ACTION)
    assert (await app.dashboard.read(app.today())).review_count == 0

    revised = replace(
        receipt, tx_date=receipt.tx_date - timedelta(days=1), income_minor=7_800_099, is_hold=True
    )
    gateway.items = [revised]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    await app.dispatch_pending()
    hold_message, keyboard = card(transport, "Изменился доход из плана")
    hold_text = transport.messages[OWNER, hold_message][0]
    assert max(map(len, hold_text.splitlines())) <= 35
    assert "Было · 80 000 ₽" in hold_text
    assert "Стало · 78 000,99 ₽" in hold_text
    assert "Поступление снова на холде" in hold_text
    assert f"Дата · {receipt.tx_date} → {revised.tx_date}" in hold_text
    assert "Разобрать операций в чате: 1" in transport.messages[OWNER, transport.pinned[OWNER]][0]
    revision = (await records(database, audit_log, action=RECEIPT_REVISION_ACTION))[0]
    notification = await records(
        database, telegram_messages, related_plan_id=plan["id"], direction="outbound"
    )
    notices = [
        row
        for row in notification
        if row["raw_payload"].get("context", {}).get("flow") == "receipt_revision"
    ]
    assert len(notices) == 1
    assert notices[0]["related_raw_tx_id"] == raw_id
    assert notices[0]["raw_payload"]["context"]["revision_id"] == revision["id"]

    acknowledge = buttons(keyboard)[0].callback
    await driver.callback(OWNER, transport.pinned[OWNER], acknowledge)
    assert not await records(database, audit_log, action=RECEIPT_REVISION_ACK_ACTION)
    callback_id = await driver.callback(OWNER, hold_message, acknowledge)
    await driver.callback(OWNER, hold_message, acknowledge)
    acknowledgement = await records(database, audit_log, action=RECEIPT_REVISION_ACK_ACTION)
    assert len(acknowledgement) == 1
    assert acknowledgement[0]["entity_id"] == str(revision["id"])
    assert acknowledgement[0]["after_state"] == {"raw_tx_id": raw_id, "plan_ids": [plan["id"]]}
    callback = (await records(database, telegram_callbacks, callback_query_id=callback_id))[0]
    assert callback["related_raw_tx_id"] == raw_id
    assert callback["related_plan_id"] == plan["id"]
    assert callback["handled_result"] == "receipt_revision_acknowledged"
    assert (OWNER, hold_message) not in transport.messages
    assert ("answer", callback_id, "✓ Просмотрено") in transport.calls
    assert "Разобрать операций в чате:" not in transport.messages[OWNER, transport.pinned[OWNER]][0]

    gateway.items = [replace(revised, income_minor=0, is_hold=False, is_deleted=True)]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    await app.dispatch_pending()
    removed = [
        call for call in transport.calls if call[0] == "send" and "Удалено в Zenmoney" in call[3]
    ]
    assert len(removed) == 1
    assert "Было · 78 000,99 ₽" in removed[0][3]
    assert "Стало · 0 ₽" in removed[0][3]
    assert max(map(len, removed[0][3].splitlines())) <= 35
    assert (await app.dashboard.read(app.today())).review_count == 1
    raw = (await records(database, raw_transactions, id=raw_id))[0]
    assert raw["is_deleted"] and raw["review_status"] == "ignored"
    assert not raw["missing_in_latest_sync"]
    assert await records(database, allocation_plans) == [plan]
    assert await records(database, ledger_entries) == ledger_before
    assert await records(database, envelope_period_state) == states_before
