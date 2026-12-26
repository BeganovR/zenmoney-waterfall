import asyncio
import json

import pytest
import test_telegram_e2e
from test_telegram_e2e import OWNER, buttons, card, records, transaction

from app.application.llm_ports import CodexAuthExpired, Completion
from app.infrastructure.db.models import ai_interactions
from app.infrastructure.llm.fake import FakeLLM

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime


@pytest.mark.parametrize("phase", ["first_send", "later_edit", "confirmed"])
async def test_sync_reports_before_enrichment_and_updates_only_pending_cards(runtime, phase):
    app, transport, gateway, driver = runtime
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    class SlowClassifier(FakeLLM):
        async def complete(self, messages, **kwargs):
            assert kwargs.get("response_format")
            started.set()
            await release.wait()
            return Completion(
                json.dumps(
                    {
                        "suggested_envelope_slug": "groceries",
                        "top_3_alternatives": ["taxi_carshare", "pharmacy"],
                        "confidence": 92,
                        "reason": "Продовольственная покупка",
                    }
                )
            )

    async def enrich() -> int:
        try:
            return await app.assistant.suggest_pending_batch(limit=10)
        finally:
            finished.set()

    app.assistant.llm = SlowClassifier()
    app.enrich_after_sync = enrich
    gateway.items = [transaction("enrichment", app.today(), 50_000, payee="Тестовый рынок")]
    try:
        await asyncio.wait_for(driver.message(OWNER, "/sync"), timeout=5)
        assert OWNER in transport.pinned
        assert not any(
            text.startswith("Синхронизация завершена") for text, _ in transport.messages.values()
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        await asyncio.wait_for(driver.message(OWNER, "/help"), timeout=5)
        card(transport, "Справка")
        assert not finished.is_set()

        message_id = None
        if phase != "first_send":
            await app.dispatch_pending()
            message_id, keyboard = card(transport, "Списание · 500 ₽")
            assert "Предложение:" not in transport.messages[OWNER, message_id][0]
            if phase == "confirmed":
                ignore = next(
                    button for button in buttons(keyboard) if button.label == "Не учитывать"
                )
                await driver.callback(OWNER, message_id, ignore.callback)
                assert (OWNER, message_id) not in transport.messages
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=5)
        await app.dispatch_pending()

        if phase == "confirmed":
            assert not any(
                text.startswith("Списание · 500 ₽") for text, _ in transport.messages.values()
            )
        else:
            updated_id, keyboard = card(transport, "Списание · 500 ₽")
            if message_id is not None:
                assert updated_id == message_id
            assert "Предложение:" not in transport.messages[OWNER, updated_id][0]
            assert [[button.label for button in row] for row in keyboard] == [
                ["✓ Продукты"],
                ["Такси/карш.", "Аптека"],
                ["Выбрать категорию"],
                ["Разделить сумму", "Не учитывать"],
            ]
            assert (
                sum(
                    call[0] == "send" and call[3].startswith("Списание · 500 ₽")
                    for call in transport.calls
                )
                == 1
            )
    finally:
        await app.stop_enrichment()


async def test_sync_coalesces_enrichment_and_cancels_on_stop(runtime):
    app, _, _, driver = runtime
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()
    second_stopped = asyncio.Event()
    calls = 0

    async def enrich() -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            await release_first.wait()
            return 0
        second_started.set()
        try:
            await asyncio.Future()
        finally:
            second_stopped.set()

    app.enrich_after_sync = enrich
    try:
        await driver.message(OWNER, "/sync")
        await asyncio.wait_for(first_started.wait(), timeout=5)
        await driver.message(OWNER, "/sync")
        await driver.message(OWNER, "/sync")
        assert calls == 1
        release_first.set()
        await asyncio.wait_for(second_started.wait(), timeout=5)
    finally:
        await app.stop_enrichment()
    assert calls == 2 and second_stopped.is_set()


async def test_expired_codex_auth_has_actionable_telegram_reply(database, runtime):
    app, transport, _, driver = runtime
    app.assistant.llm = FakeLLM([CodexAuthExpired()])
    await driver.message(OWNER, "Сколько осталось?")
    card(transport, CodexAuthExpired.message)
    replies = await records(database, ai_interactions, session_id=app.session(OWNER))
    assert replies[0]["assistant_reply"] == CodexAuthExpired.message
    assert await app.assistant._recent_dialogue(app.session(OWNER)) == []
