from datetime import UTC, datetime

import pytest
import test_telegram_e2e
from test_telegram_e2e import OWNER, buttons, records, transaction

from app.application.ledger_store import (
    audit,
    ensure_states,
    goal_posting_totals,
    net_reimbursement,
    write_postings,
)
from app.domain.ledger import Posting
from app.infrastructure.db.models import envelopes, one_off_goals

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime


async def test_fund_deficit_offer_covers_from_goal_and_leaves_cash_to_reimburse(database, runtime):
    app, transport, gateway, driver = runtime
    app.clock = lambda: datetime(2026, 12, 4, 12, tzinfo=UTC)
    await driver.message(OWNER, "/start")
    day = app.today()
    async with database.transaction() as repo:
        goal = await repo.get(one_off_goals, slug="sample_gifts")
        fund = await repo.get(envelopes, slug="pharmacy")
        await ensure_states(repo, ["2026-12"])
        audit_id = await audit(
            repo,
            actor="user",
            entity_type="one_off_goal",
            entity_id=goal["id"],
            action="fund_goal",
        )
        await write_postings(
            repo,
            (Posting("allocation", 2_000_000, goal_id=goal["id"]),),
            audit_id=audit_id,
            day=day,
        )
        await repo.update(one_off_goals, one_off_goals.c.id == goal["id"], status="funded")
    gateway.items = [transaction("urgent-medication", day, 120_000, payee="Лекарства")]
    await app.sync(day)
    await app.dispatch_pending()

    def callback(prefix):
        return next(
            (message_id, item.callback)
            for (chat, message_id), (_, keyboard) in transport.messages.items()
            if chat == OWNER
            for item in buttons(keyboard)
            if item.label.startswith(prefix)
        )

    operation_id, choose = callback("Выбрать категорию")
    await driver.callback(OWNER, operation_id, choose)
    _, funds = callback("Фонды · копилки (")
    await driver.callback(OWNER, operation_id, funds)
    _, pharmacy = callback("Аптека")
    await driver.callback(OWNER, operation_id, pharmacy)
    assert (OWNER, operation_id) not in transport.messages
    offer_id, cover = callback("Покрыть 1 200 ₽")
    assert "К возврату на карту по операции: 1 200 ₽" in transport.messages[OWNER, offer_id][0]
    assert "Можно покрыть из «Подарки друзьям»." in transport.messages[OWNER, offer_id][0]
    await driver.callback(OWNER, offer_id, cover)
    assert (OWNER, offer_id) not in transport.messages
    assert (await app.budget_commands.reallocation_options(fund["id"]))["deficit_minor"] == 0
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 120_000
        assert (await goal_posting_totals(repo, goal["id"]))[goal["id"]] == (1_880_000, 0)
    assert (await records(database, one_off_goals, id=goal["id"]))[0]["status"] == "active"
