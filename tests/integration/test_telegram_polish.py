import asyncio
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import test_telegram_e2e
from sqlalchemy import func, select
from test_telegram_e2e import OWNER, buttons, card, records, transaction

from app.application.ai_service import SYSTEM_PROMPT, UNAVAILABLE_REPLY
from app.application.ledger_store import audit, ensure_states, write_postings
from app.application.llm_ports import Completion
from app.domain.ledger import Posting
from app.infrastructure.db.models import (
    ai_interactions,
    allocation_plans,
    audit_log,
    envelopes,
    ledger_entries,
    raw_transactions,
    telegram_messages,
)
from app.infrastructure.llm.fake import FakeLLM
from app.interfaces.telegram.runtime import COMMANDS
from app.worker import REVIEW_PREDICTIONS_CHANNEL

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime


class RecordingLLM(FakeLLM):
    def __init__(self):
        super().__init__()
        self.messages = []

    async def complete(self, messages, **kwargs):
        self.messages.append(list(messages))
        return Completion("Уточните категорию.")


async def test_memory_uses_six_recent_turns_and_new_resets_it(database, runtime):
    app, transport, _, driver = runtime
    llm = app.assistant.llm = RecordingLLM()
    session = app.session(OWNER)
    now = datetime.now(UTC)
    async with database.transaction() as repo:
        inbound = await repo.insert(
            telegram_messages,
            direction="inbound",
            chat_id=OWNER,
            message_type="text",
            raw_payload={},
        )
        template = {
            "session_id": session,
            "telegram_message_id": inbound["id"],
            "model_name": "test",
            "system_prompt": SYSTEM_PROMPT,
            "user_prompt": "архаичная запись",
            "assistant_reply": "исключить",
        }
        for overrides in (
            {"created_at": now - timedelta(minutes=61)},
            {"assistant_reply": UNAVAILABLE_REPLY},
            {"system_prompt": "Другая роль"},
            {"telegram_message_id": None},
            {"session_id": uuid4()},
        ):
            await repo.insert(ai_interactions, **(template | overrides))
        for n in range(7):
            await repo.insert(
                ai_interactions,
                **(
                    template
                    | {
                        "user_prompt": f'{{"request":"ход {n}"}}' if n != 6 else "а" * 850,
                        "assistant_reply": str(n) * 850,
                        "created_at": now - timedelta(minutes=7 - n),
                    }
                ),
            )
    await driver.message(OWNER, "Уточни предыдущую реплику")
    history = llm.messages[0][1:-1]
    assert [item["content"] for item in history[::2]] == [
        "ход 1",
        "ход 2",
        "ход 3",
        "ход 4",
        "ход 5",
        "а" * 800,
    ]
    assert [item["content"] for item in history[1::2]] == [str(n) * 800 for n in range(1, 7)]
    assert transport.typing_calls == [OWNER]

    await driver.message(OWNER, "/new")
    card(transport, "Новый диалог")
    resets = await records(database, audit_log, action="reset_session")
    assert [row["entity_id"] for row in resets] == [str(session)]
    await driver.message(OWNER, "Другой вопрос")
    assert [item["role"] for item in llm.messages[-1]] == ["system", "user"]


async def test_dashboard_skips_unchanged_edits_after_audit_and_restart(database, runtime):
    app, transport, _, driver = runtime
    await driver.message(OWNER, "/start")
    pinned = transport.pinned[OWNER]
    for _ in range(2):
        async with database.transaction() as repo:
            new_marker = await audit(
                repo, actor="user", entity_type="test", entity_id="1", action="update"
            )
        app.dashboard_requests.clear()
        app.last_displayed.clear()
        await app.dispatch_pending()
        assert app.last_displayed[OWNER][-1] == new_marker
        assert transport.pinned[OWNER] == pinned
    assert not await records(database, telegram_messages, direction="edited")
    await transport.delete(OWNER, pinned)
    await driver.message(OWNER, "/dashboard")
    assert transport.pinned[OWNER] != pinned


async def test_worker_notification_refreshes_the_active_reviews(database, runtime, monkeypatch):
    app, *_ = runtime
    refreshed = asyncio.Event()

    async def refresh(*, review_queue):
        assert review_queue
        refreshed.set()

    monkeypatch.setattr(app, "refresh_dashboards", refresh)
    listener = asyncio.create_task(app.listen_review_predictions())
    try:
        async with asyncio.timeout(5):
            while not refreshed.is_set():
                async with database.transaction() as repo:
                    await repo.session.execute(
                        select(func.pg_notify(REVIEW_PREDICTIONS_CHANNEL, ""))
                    )
                await asyncio.sleep(0.025)
    finally:
        listener.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listener


async def test_previous_month_reminder_is_emitted_once_only_with_postings(database, runtime):
    app, transport, _, driver = runtime
    app.clock = lambda: datetime(2027, 1, 1, 12, tzinfo=UTC)
    async with database.transaction() as repo:
        await ensure_states(repo, ("2026-12",))
    await driver.message(OWNER, "/start")
    await app.dispatch_pending()
    assert not await records(database, audit_log, action="close_month_prompt")

    async with database.transaction() as repo:
        category = await repo.get(envelopes, slug="groceries")
        marker = await audit(repo, actor="user", entity_type="fixture", entity_id=1, action="post")
        await write_postings(
            repo,
            (Posting("allocation", 10_000, category["id"], year_month="2026-12"),),
            audit_id=marker,
            day=date(2026, 12, 31),
        )
    await app.dispatch_pending()
    await app.dispatch_pending()
    _, keyboard = card(transport, "Закрыть месяц · 2026-12")
    assert buttons(keyboard)[0].label == "✓ Закрыть месяц"
    marker = f"telegram:close_month_prompt:2026-12:{OWNER}"
    assert len(await records(database, audit_log, idempotency_key=marker)) == 1
    assert (
        sum(item[0].startswith("Закрыть месяц · 2026-12") for item in transport.messages.values())
        == 1
    )


async def test_last_reopens_five_classified_operations_and_posts_reversal(database, runtime):
    app, transport, gateway, driver = runtime
    app.clock = lambda: datetime(2026, 12, 2, 12, tzinfo=UTC)
    gateway.items = [
        transaction(f"last-{n}", app.today(), 10_000 + n * 100, payee=f"Покупка {n}")
        for n in range(7)
    ]
    await driver.message(OWNER, "/sync")
    assert transport.typing_calls == [OWNER]
    groceries = (await records(database, envelopes, slug="groceries"))[0]
    for n in range(6):
        row = (await records(database, raw_transactions, zenmoney_tx_id=f"last-{n}"))[0]
        await app.reviews.review.confirm(
            row["id"], {groceries["id"]: row["outcome_minor"]}, idempotency_key=f"last-fixture:{n}"
        )
    await driver.message(OWNER, "/last")
    message_id, keyboard = card(transport, "Последние операции")
    rendered = transport.messages[OWNER, message_id][0]
    assert "2 дек · Покупка 5 · −105 ₽\nПродукты" in rendered
    assert "Покупка 0" not in rendered and "Покупка 6" not in rendered
    assert len(buttons(keyboard)) == 5
    assert buttons(keyboard)[0].label == "Изменить · Покупка 5"
    await driver.callback(OWNER, message_id, buttons(keyboard)[0].callback)
    reopen, _ = card(transport, "Списание · 105 ₽")
    await driver.message(OWNER, "Кафе и рестораны", reply=reopen)
    row = (await records(database, raw_transactions, zenmoney_tx_id="last-5"))[0]
    entries = await records(database, ledger_entries, raw_tx_id=row["id"])
    assert sum(entry["entry_type"] == "reversal" for entry in entries) == 1
    await driver.message(OWNER, "/help")
    help_id, _ = card(transport, "Справка")
    assert all(f"/{cmd} ·" in transport.messages[OWNER, help_id][0] for cmd in COMMANDS)


async def test_successful_plan_change_cleans_up_the_reply_prompt(database, runtime, monkeypatch):
    app, transport, _, driver = runtime
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        plan = await repo.insert(
            allocation_plans,
            year_month="2026-12",
            total_income_minor=5_000,
            window_end_date=date(2026, 12, 5),
            transfer_summary={},
        )
    prompt = await app.client.send(
        OWNER,
        "Ответьте строками Номер = сумма",
        kind="waterfall_plan",
        plan_id=plan["id"],
        context={"flow": "change", "original": 41},
    )
    updated = object()
    amend = AsyncMock(return_value=updated)
    show = AsyncMock()
    monkeypatch.setattr(app.plans.waterfall, "amend", amend)
    monkeypatch.setattr(app.plans, "show", show)
    reply_id = await driver.message(OWNER, "1 = 23,40", reply=prompt)
    assert amend.await_args.args == (plan["id"], {1: 2340})
    show.assert_awaited_once_with(OWNER, updated, 41)
    assert (OWNER, prompt) not in transport.messages
    events = await records(database, telegram_messages, telegram_message_id=prompt)
    assert any(event["raw_payload"].get("delivery") == "removed" for event in events)
    (removed,) = await records(
        database, telegram_messages, telegram_message_id=reply_id, direction="edited"
    )
    assert removed["raw_payload"]["context"]["flow"] == "completed_user_reply"


async def test_typing_repeats_every_four_seconds_and_cancels(runtime, monkeypatch):
    app, transport, _, _ = runtime
    first_tick = asyncio.Event()
    next_tick = asyncio.Event()
    release_first = asyncio.Event()
    never = asyncio.Event()
    delays = []
    sleep = asyncio.sleep

    async def virtual_sleep(delay):
        if delay == 0:
            await sleep(0)
            return
        delays.append(delay)
        if len(delays) == 1:
            first_tick.set()
            await release_first.wait()
        else:
            next_tick.set()
            await never.wait()

    monkeypatch.setattr("app.interfaces.telegram.runtime.asyncio.sleep", virtual_sleep)
    async with app._typing(OWNER):
        await asyncio.wait_for(first_tick.wait(), timeout=1)
        assert transport.typing_calls == [OWNER]
        release_first.set()
        await asyncio.wait_for(next_tick.wait(), timeout=1)
        assert transport.typing_calls == [OWNER, OWNER]
    assert delays == [4, 4]
