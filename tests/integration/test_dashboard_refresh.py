from datetime import UTC, date, datetime

import pytest
import test_telegram_e2e
from test_telegram_e2e import OWNER, records

from app.application.budget_commands import BudgetCommands
from app.infrastructure.db.models import (
    accounts,
    envelopes,
    ledger_entries,
    sync_state,
    telegram_chats,
    telegram_messages,
    timeline_overrides,
)

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime


async def test_mini_app_change_edits_pinned_dashboard_without_sync(database, runtime):
    app, transport, _, driver = runtime
    app.mini_app_url = "https://waterfall.example/mini-app"
    app.clock = lambda: datetime(2026, 12, 1, 10, tzinfo=UTC)
    async with database.transaction() as repo:
        await repo.update(accounts, accounts.c.current_balance_minor != 0, current_balance_minor=0)
    await driver.message(OWNER, "/start")
    message_id = transport.pinned[OWNER]
    text, keyboard = transport.messages[OWNER, message_id]
    assert [button.label for row in keyboard for button in row] == ["План и Календарь"]
    assert keyboard[0][0].web_app_url == app.mini_app_url

    household = (await records(database, envelopes, slug="household"))[0]
    await BudgetCommands(database, app.today).update_envelope(
        household["id"], {"monthly_plan_minor": 12_345_600}
    )
    await app.dispatch_pending()
    updated, _ = transport.messages[OWNER, message_id]
    assert updated != text
    assert "07.12 Здоровье · 3 000 ₽ с 04.12" in text.replace("\u00a0", " ")
    assert "07.12 Здоровье · 3 000 ₽ с 04.12" in updated.replace("\u00a0", " ")
    assert "из 123 456" not in text.replace("\u00a0", " ")
    assert "из 123 456" in updated.replace("\u00a0", " ")
    assert transport.pinned[OWNER] == message_id
    state = (await records(database, sync_state, id=1))[0]
    assert state["last_sync_at"] is None
    async with database.transaction() as repo:
        chat = await repo.get(telegram_chats, chat_id=OWNER)
    assert chat["pinned_message_id"] == message_id

    await app.dispatch_pending()
    edits = await records(database, telegram_messages, direction="edited", message_type="dashboard")
    assert len(edits) == 1
    assert edits[0]["telegram_message_id"] == message_id


async def test_balanced_dashboard_without_mini_app_has_no_buttons(database, runtime):
    _, transport, _, driver = runtime
    async with database.transaction() as repo:
        await repo.update(accounts, accounts.c.current_balance_minor != 0, current_balance_minor=0)
    await driver.message(OWNER, "/start")
    assert transport.messages[OWNER, transport.pinned[OWNER]][1] == ()


async def test_paid_before_launch_bills_stop_consuming_cashflow(database, runtime):
    app, _, _, _ = runtime
    app.clock = lambda: datetime(2026, 11, 29, 10, tzinfo=UTC)
    commands = BudgetCommands(database, app.today)
    rows = await records(database, envelopes, layer="mandatory", is_active=True)
    health = next(row for row in rows if row["slug"] == "health_fixed")
    async with database.transaction() as repo:
        await repo.insert(
            timeline_overrides,
            event_key=f"bill:{health['id']}:2026-11",
            kind="bill",
            scheduled_date=date(2026, 11, 7),
            is_paid=True,
        )
    bill_ids = [
        f"bill:{row['id']}:2026-11"
        for row in rows
        if row["due_day"] <= 28 and row["id"] != health["id"]
    ]
    for bill_id in bill_ids:
        timeline = await commands.edit_event(bill_id)
    events = {event["id"]: event for window in timeline["windows"] for event in window["events"]}
    for bill_id in bill_ids:
        assert events[bill_id]["paid"] and not events[bill_id]["overdue"]
        assert not events[bill_id.replace("2026-11", "2026-12")]["paid"]
    loan = next(row for row in rows if row["slug"] == "loans")
    assert not events[f"bill:{loan['id']}:2026-11"]["paid"]
    view = await app.dashboard.read(app.today())
    assert view.bills[0].due.isoformat() == "2026-11-30"
    assert not any(
        event["id"].startswith(f"bill:{health['id']}:2026-11") for event in events.values()
    )
    assert not await records(database, ledger_entries)
