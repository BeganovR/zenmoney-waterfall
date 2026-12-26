import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.engine import RowMapping

from app.application.ai_service import NO_RESULT_REPLY, UNAVAILABLE_REPLY, AiService
from app.application.budget_service import BudgetReadService
from app.application.ledger_store import audit, ensure_states, write_postings
from app.application.llm_ports import AiUnavailable, Completion, ToolCall
from app.application.ports import AccountSnapshot, TransactionPage, TransactionSnapshot
from app.application.review_service import ReviewService
from app.application.sync_service import SyncService
from app.application.waterfall_service import read_cashflow_snapshot
from app.domain.ledger import Posting
from app.domain.weekly import month_key
from app.infrastructure.db.models import (
    accounts,
    ai_interactions,
    allocation_plan_items,
    allocation_plans,
    audit_log,
    budget_periods,
    classification_events,
    envelopes,
    income_sources,
    ledger_entries,
    merchant_rules,
    one_off_goals,
    raw_transactions,
    telegram_callbacks,
    telegram_chats,
    telegram_messages,
)
from app.infrastructure.db.seed import seed_configuration
from app.infrastructure.llm.fake import FakeLLM, FakeSTT
from app.interfaces.telegram.runtime import COMMANDS, TelegramApplication
from app.interfaces.telegram.transport import FakeTelegram
from tests.budget_fixtures import (
    BINDINGS,
    CREDIT_CARD,
    DAILY,
    SHARED,
    TRANSIT,
    configure_test_budget,
)

pytestmark = pytest.mark.integration
OWNER = 40001
MARINA = 40002


def telegram_now():
    return datetime.now(UTC) + timedelta(minutes=5)


BOT_TOKEN = "42:fake_telegram_token"


class FakeHistory:
    def __init__(self):
        self.items = []

    async def list_accounts(self):
        return [
            AccountSnapshot(
                external,
                f"Счёт {external[-8:]}",
                "Тестовый банк",
                "card",
                "RUB",
                600_000,
                False,
                True,
                {"id": external},
            )
            for external in dict.fromkeys(account for account, _, _ in BINDINGS)
        ]

    async def list_categories(self):
        return {}

    async def list_transactions(self, start, end, cursor=None):
        return TransactionPage(
            tuple(tx for tx in self.items if start <= tx.tx_date <= end),
            None,
        )


def transaction(key, day, amount, *, incoming=False, payee=None, hold=False):
    return TransactionSnapshot(
        key,
        day,
        None if incoming else DAILY,
        0 if incoming else amount,
        SHARED if incoming else None,
        amount if incoming else 0,
        payee,
        None,
        None,
        hold,
        False,
        {"id": key, "test": amount, "merchantId": "verified-merch" if payee else None},
    )


@pytest.fixture
async def runtime(database, monkeypatch):
    async with database.transaction() as repo:
        for external_id, _, _ in BINDINGS:
            if not await repo.get(accounts, zenmoney_account_id=external_id):
                await repo.insert(
                    accounts,
                    zenmoney_account_id=external_id,
                    title=f"Счёт {external_id[-8:]}",
                    institution="Тестовый банк",
                    current_balance_minor=600_000,
                )
    await configure_test_budget(database, monkeypatch, seed_configuration)
    gateway = FakeHistory()
    sync = SyncService(database, gateway)
    transport = FakeTelegram()
    assistant = AiService(database, FakeLLM(), stt=FakeSTT("Кафе и рестораны"))
    app = TelegramApplication(
        database,
        transport,
        allowed_user_id=OWNER,
        sync=sync.sync,
        fresh_sync=AsyncMock(return_value=True),
        assistant=assistant,
        clock=telegram_now,
        group_seconds=0,
        secrets=(BOT_TOKEN,),
    )
    async with Bot(BOT_TOKEN) as bot:
        yield app, transport, gateway, Driver(bot, app.dispatcher())
    await assistant.aclose()


class Driver:
    def __init__(self, bot, dispatcher):
        self.bot = bot
        self.dispatcher = dispatcher
        self.index = 1000

    def next(self):
        self.index += 1
        return self.index

    @staticmethod
    def user(user_id):
        return {"id": user_id, "is_bot": False, "first_name": "R"}

    @staticmethod
    def bot_message(chat, message_id, *, kind="private"):
        return {
            "message_id": message_id,
            "date": int(telegram_now().timestamp()),
            "chat": {"id": chat, "type": kind, "first_name": "R"},
            "text": "Карточка",
            "from": {"id": 42, "is_bot": True, "first_name": "Bot"},
        }

    async def message(self, user_id, text=None, *, reply=None, voice=None, group=None):
        idx = self.next()
        payload = self.bot_message(
            group if group else user_id, idx, kind="group" if group else "private"
        )
        payload["from"] = self.user(user_id)
        if text:
            payload["text"] = text
        else:
            del payload["text"]
        if voice:
            payload["voice"] = {"file_id": voice, "file_unique_id": voice, "duration": 3}
        if reply:
            payload["reply_to_message"] = self.bot_message(user_id, reply)
        await self.dispatcher.feed_raw_update(self.bot, {"update_id": idx, "message": payload})
        return idx

    async def callback(self, user_id, message_id, data, *, callback_id=None):
        idx = self.next()
        payload = {
            "id": callback_id or str(idx),
            "chat_instance": "private",
            "from": self.user(user_id),
            "message": self.bot_message(user_id, message_id),
            "data": data,
        }
        await self.dispatcher.feed_raw_update(
            self.bot, {"update_id": idx, "callback_query": payload}
        )
        return payload["id"]


async def records(database, table, **filters) -> list[RowMapping]:
    async with database.transaction() as repo:
        return await repo.rows(
            table,
            *(table.c[key] == value for key, value in filters.items()),
            order_by=(table.c.id,),
        )


def card(transport, prefix):
    return next(
        (message_id, buttons)
        for (_, message_id), (text, buttons) in transport.messages.items()
        if text.startswith(prefix)
    )


def buttons(keyboard):
    return [button for row in keyboard for button in row]


async def test_dashboard_pin_edit_recreation_and_outer_middleware(database, runtime):
    _, transport, _, driver = runtime
    await driver.message(MARINA, f"/start {BOT_TOKEN}")
    await driver.message(OWNER, "/start", group=-400)
    await driver.callback(MARINA, 1, "d:refresh")
    assert transport.calls == []
    foreign_callback = (await records(database, telegram_callbacks, chat_id=MARINA))[0]
    assert foreign_callback["handled_result"] == "ignored"
    foreign_message = (await records(database, telegram_messages, chat_id=MARINA))[0]
    assert BOT_TOKEN not in str(foreign_message)
    assert foreign_message["text_content"] == "/start [скрыто]"
    await driver.message(OWNER, "/start")
    message_id = transport.pinned[OWNER]
    pin_notice = driver.next()
    payload = driver.bot_message(OWNER, pin_notice)
    payload.pop("text")
    payload["pinned_message"] = driver.bot_message(OWNER, message_id)
    transport.messages[OWNER, pin_notice] = ("", ())
    transport.html_messages[OWNER, pin_notice] = ""
    await driver.dispatcher.feed_raw_update(
        driver.bot, {"update_id": pin_notice, "message": payload}
    )
    assert ("delete", OWNER, pin_notice) in transport.calls
    assert (OWNER, pin_notice) not in transport.messages
    assert transport.pinned[OWNER] == message_id
    pin_records = await records(database, telegram_messages, telegram_message_id=pin_notice)
    assert pin_records[-1]["raw_payload"]["delivery"] == "removed"
    async with database.transaction() as repo:
        await repo.update(
            accounts,
            accounts.c.zenmoney_account_id == DAILY,
            current_balance_minor=145_001,
        )
    await driver.message(OWNER, "/dashboard")
    await driver.message(OWNER, "/start")
    assert transport.pinned[OWNER] == message_id
    assert "1 450 ₽" in transport.messages[OWNER, message_id][0]
    dashboard_html = transport.html_messages[OWNER, message_id]
    assert "<b>Повседневная карта — 1 450 ₽</b>\n\n" in dashboard_html
    assert "<i>На неделю" in dashboard_html
    assert "🛒 Продукты —" in dashboard_html and "<i>из " in dashboard_html
    assert (
        "На Карте лишние <b>+1 450 ₽</b> → <i>добавить в конверт в Mini App</i>" in dashboard_html
    )
    assert not any(mark in dashboard_html for mark in ("<pre>", "█", "░"))
    assert dashboard_html.count("<blockquote>") == 1
    assert "<code>" not in dashboard_html
    assert sum(record[0] == "send" for record in transport.calls) == 1
    assert sum(record[0] == "edit" for record in transport.calls) == 1
    await transport.delete(OWNER, message_id)
    await driver.message(OWNER, "/dashboard")
    assert transport.pinned[OWNER] != message_id
    async with database.transaction() as repo:
        db_state = await repo.get(telegram_chats, chat_id=OWNER)
    assert db_state["pinned_message_id"] == transport.pinned[OWNER]
    edited = await records(
        database, telegram_messages, message_type="dashboard", direction="edited"
    )
    assert edited[0]["raw_payload"]["delivery"] == "confirmed"
    assert edited[0]["raw_payload"]["response"]["message_id"] == message_id


async def test_outer_middleware_deduplicates_retries_and_redacts_pasted_api_keys(database, runtime):
    _, transport, _, driver = runtime
    message_id = driver.next()
    key = "sk-" + "k" * 32
    payload = driver.bot_message(MARINA, message_id)
    payload["from"] = driver.user(MARINA)
    payload["text"] = f"Сторонний ключ {key}"
    update = {"update_id": message_id, "message": payload}
    await driver.dispatcher.feed_raw_update(driver.bot, update)
    await driver.dispatcher.feed_raw_update(driver.bot, update)
    caption = {field: value for field, value in payload.items() if field != "text"}
    caption["caption"] = f"Подпись {key}"
    edit = {"update_id": driver.next(), "edited_message": caption}
    await driver.dispatcher.feed_raw_update(driver.bot, edit)
    rows = await records(database, telegram_messages, chat_id=MARINA)
    assert transport.calls == []
    assert [item["text_content"] for item in rows] == [
        "Сторонний ключ [скрыто]",
        "Подпись [скрыто]",
    ]
    assert key not in str(rows)
    assert rows[0]["raw_payload"]["message"]["text"] == "Сторонний ключ [скрыто]"
    assert rows[1]["raw_payload"]["edited_message"]["caption"] == "Подпись [скрыто]"


async def test_live_review_split_reply_voice_reassignment_and_outbound_audit(database, runtime):
    app, transport, gateway, driver = runtime
    day = app.today()
    gateway.items = [transaction("old", day - timedelta(days=50), 90_000, payee="Архив")]
    await SyncService(database, gateway).backfill(day - timedelta(days=60), day)
    gateway.items += [
        transaction("bill", day, 142_000, payee="Перекрёсток ☕"),
        transaction("voice", day, 20_000, payee="Булочная"),
    ]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    first, rows = card(transport, "Списание · 1 420 ₽")
    assert not any(text.startswith("Списание · 200 ₽") for text, _ in transport.messages.values())
    callback = next(
        button.callback for button in buttons(rows) if button.label == "Разделить сумму"
    )
    callback_id = await driver.callback(OWNER, first, callback)
    await driver.callback(OWNER, first, callback, callback_id=callback_id)
    prompt, _ = card(transport, "Как разделить сумму?")
    assert (
        sum(
            call[0] == "edit" and call[3].startswith("Как разделить сумму?")
            for call in transport.calls
        )
        == 1
    )
    invalid = await driver.message(OWNER, "Продукты = 1\nКафе и рестораны = 300", reply=prompt)
    row = (await records(database, raw_transactions, zenmoney_tx_id="bill"))[0]
    assert row["review_status"] == "pending_review"
    warning = next(
        entry["telegram_message_id"]
        for entry in await records(database, telegram_messages, related_raw_tx_id=row["id"])
        if entry["raw_payload"].get("context", {}).get("flow") == "review_clarification"
    )
    assert (OWNER, warning) in transport.messages
    assert not await records(
        database, telegram_messages, telegram_message_id=invalid, direction="edited"
    )
    valid = await driver.message(OWNER, "Продукты = 1 120\nКафе и рестораны = 300", reply=prompt)
    assert (OWNER, warning) not in transport.messages
    (removed,) = await records(
        database, telegram_messages, telegram_message_id=invalid, direction="edited"
    )
    assert removed["raw_payload"]["delivery"] == "removed"
    (removed,) = await records(
        database, telegram_messages, telegram_message_id=valid, direction="edited"
    )
    assert removed["raw_payload"]["context"]["flow"] == "completed_user_reply"
    row = (await records(database, raw_transactions, zenmoney_tx_id="bill"))[0]
    assert row["review_status"] == "split"
    raw_id = row["id"]
    assert (await records(database, telegram_callbacks, callback_query_id=callback_id))[0][
        "related_raw_tx_id"
    ] == raw_id
    assert (
        len(
            await records(
                database, telegram_messages, message_type="review_card", related_raw_tx_id=raw_id
            )
        )
        >= 2
    )
    assert "Списание · 200 ₽" in transport.messages[OWNER, first][0]
    await driver.message(OWNER, f"/review {raw_id}")
    reopen, _ = card(transport, "Списание · 1 420 ₽")
    await driver.message(OWNER, "Продукты", reply=reopen)
    ledger = await records(database, ledger_entries, raw_tx_id=raw_id)
    assert sum(entry["entry_type"] == "reversal" for entry in ledger) == 2
    assert sum(entry["amount_minor"] for entry in ledger) == 142_000
    second, _ = card(transport, "Списание · 200 ₽")
    assert second == first
    transport.files["voice-one"] = b"data"
    await driver.message(OWNER, reply=second, voice="voice-one")
    voice = (await records(database, telegram_messages, message_type="voice"))[0]
    assert voice["voice_transcript"] == "Кафе и рестораны"
    (removed,) = await records(
        database,
        telegram_messages,
        telegram_message_id=voice["telegram_message_id"],
        direction="edited",
    )
    assert removed["raw_payload"]["delivery"] == "removed"
    assert (await records(database, ai_interactions, telegram_message_id=voice["id"]))[0][
        "model_name"
    ] == "fake-stt-local"
    old = (await records(database, raw_transactions, zenmoney_tx_id="old"))[0]
    assert not await records(database, telegram_messages, related_raw_tx_id=old["id"])
    assert "Разобрать операций в чате:" not in transport.messages[OWNER, transport.pinned[OWNER]][0]


async def test_income_confirmation_groups_waterfall_and_double_click_is_idempotent(
    database, runtime
):
    app, transport, gateway, driver = runtime
    day = app.today()
    gateway.items = [
        transaction("advance", day, 5_000_000, incoming=True, payee="Аванс"),
        transaction("other", day, 3_000_000, incoming=True, payee="Стипендия"),
        transaction("refund", day, 15_000, incoming=True, payee="Возврат"),
    ]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    for prefix in ("Поступление · +50 000 ₽", "Поступление · +30 000 ₽"):
        message_id, rows = card(transport, prefix)
        labels = {button.label: button.callback for button in buttons(rows)}
        assert set(labels) == {
            "Доход → Водопад",
            "🎯 В цель",
            "Возврат товара",
            "Не учитывать",
            "Пропустить пока",
        }
        await driver.callback(OWNER, message_id, labels["Доход → Водопад"])
        picker, options = card(transport, "Источник дохода")
        choices = {button.label: button.callback for button in buttons(options)}
        assert "Доп. доход" in choices
        callback_id = await driver.callback(
            OWNER, picker, choices["Стипендия" if "+30 000" in prefix else "Другой доход"]
        )
        assert transport.calls[-1] == ("answer", callback_id, "Доход учтён · считаю план")
    irregular = (await records(database, raw_transactions, zenmoney_tx_id="advance"))[0]
    assert irregular["review_status"] == "confirmed" and irregular["income_source_id"] is None
    assert (await records(database, raw_transactions, zenmoney_tx_id="other"))[0][
        "income_source_id"
    ] is not None
    refund_id, refund_rows = card(transport, "Поступление · +150 ₽")
    refund = next(
        button.callback for button in buttons(refund_rows) if button.label == "Возврат товара"
    )
    await driver.callback(OWNER, refund_id, refund)
    choice_id, choices = card(transport, "Категория возврата")
    groceries = next(button.callback for button in buttons(choices) if button.label == "Продукты")
    await driver.callback(OWNER, choice_id, groceries)
    await app.dispatch_pending()
    plan_id, plan_rows = card(transport, "ПОСТУПЛЕНИЕ · +80 000 ₽")
    plan = (await records(database, allocation_plans))[0]
    assert plan["total_income_minor"] == 8_000_000
    assert len(plan["trigger_raw_tx_ids"]) == 2
    assert all(
        transfer["account_from_id"] != transfer["account_to_id"]
        for transfer in plan["transfer_summary"]["transfers"]
    )
    await app.dispatch_pending()
    assert (
        sum(call[0] == "send" and call[3].startswith("ПОСТУПЛЕНИЕ") for call in transport.calls)
        == 1
    )
    apply = next(
        button.callback for button in buttons(plan_rows) if button.label == "✓ Перевёл и применил"
    )
    applied = await driver.callback(OWNER, plan_id, apply)
    assert ("answer", applied, "✓ План применён") in transport.calls
    assert (OWNER, plan_id) not in transport.messages
    await driver.callback(OWNER, plan_id, apply)
    final = (await records(database, allocation_plans, id=plan["id"]))[0]
    assert final["status"] == "applied"
    assert len(await records(database, audit_log, action="apply_plan")) == 1
    assert len(await records(database, telegram_callbacks, related_plan_id=plan["id"])) == 2
    refund_row = (await records(database, raw_transactions, zenmoney_tx_id="refund"))[0]
    refund_event = (await records(database, classification_events, raw_tx_id=refund_row["id"]))[-1]
    assert refund_event["chosen_action"] == "refund"
    async with database.transaction() as repo:
        groceries = await repo.session.scalar(
            select(envelopes.c.id).where(envelopes.c.slug == "groceries")
        )
    assert refund_event["chosen_envelope_id"] == groceries


async def test_plan_details_group_p3_bills_by_role(database, runtime):
    app, transport, _, driver = runtime
    day = app.today()
    month = day.strftime("%Y-%m")
    async with database.transaction() as repo:
        await repo.insert(budget_periods, year_month=month)
        shared = await repo.get(accounts, zenmoney_account_id=SHARED)
        daily = await repo.get(accounts, zenmoney_account_id=DAILY)
        plan = await repo.insert(
            allocation_plans,
            year_month=month,
            total_income_minor=335_050,
            window_end_date=day,
            transfer_summary={
                "as_of": day.isoformat(),
                "retained": [
                    {
                        "account_id": daily["id"],
                        "account_role": "daily_card",
                        "amount_minor": 85_050,
                    },
                ],
                "transfers": [
                    {
                        "account_from_id": daily["id"],
                        "account_to_id": shared["id"],
                        "amount_minor": 250_000,
                    },
                ],
            },
        )
        for slug, role, amount in (
            ("gym_1", "gateway", 250_000),
            ("groceries", "daily_card", 85_050),
        ):
            envelope = await repo.get(envelopes, slug=slug)
            await repo.insert(
                allocation_plan_items,
                plan_id=plan["id"],
                year_month=month,
                priority_tier="P3",
                target_type="envelope",
                envelope_id=envelope["id"],
                account_role=role,
                amount_minor=amount,
                reason="test",
            )
    await driver.message(OWNER, "/plan")
    message, keyboard = card(transport, "ПОСТУПЛЕНИЕ")
    text = transport.messages[OWNER, message][0]
    assert "Оставить из поступления" in text
    assert "— 850,50 ₽\nНа повседневные конверты (Продукты)" in text
    assert "в т.ч. счета" not in text
    details = next(
        button.callback for button in buttons(keyboard) if button.label == "Детали по конвертам"
    )
    await driver.callback(OWNER, message, details)
    message, _ = card(transport, "Распределение до")
    text = transport.messages[OWNER, message][0]
    assert f"Обязательные счета\nСпортзал · 2 500 ₽ · {month}" in text
    assert f"Повседневные конверты\nПродукты · 850,50 ₽ · {month}" in text


async def test_envelopes_command_shows_reserved_and_available_amounts(database, runtime):
    app, transport, _, driver = runtime
    today = app.today()
    async with database.transaction() as repo:
        await ensure_states(repo, [month_key(today)])
        gym = await repo.get(envelopes, slug="gym_1")
        groceries = await repo.get(envelopes, slug="groceries")
        fund = await repo.get(envelopes, slug="pharmacy")
        goal = await repo.get(one_off_goals, slug="sample_gifts")
        audit_id = await audit(
            repo, actor="user", entity_type="budget", entity_id="test", action="seed_test"
        )
        await write_postings(
            repo,
            [
                Posting("allocation", 87_000, gym["id"]),
                Posting("allocation", 300_000, groceries["id"]),
                Posting("expense", 5_050, groceries["id"]),
                Posting("allocation", 100_000, fund["id"]),
                Posting("allocation", 200_000, goal_id=goal["id"]),
                Posting("expense", 50_000, goal_id=goal["id"]),
                Posting("gap_reserve", 500_000, note="gateway_gap_reserve"),
            ],
            audit_id=audit_id,
            day=today,
        )
    assert COMMANDS["envelopes"] == "Где лежат деньги по конвертам и счетам"
    await driver.message(OWNER, "/envelopes")
    message, _ = card(transport, "Резервы и остатки")
    text = transport.messages[OWNER, message][0]
    assert f"Счёт {SHARED[-8:]} · в банке 6 000 ₽" in text
    assert f"Счёт {DAILY[-8:]} · в банке 6 000 ₽" in text
    assert "Отложено на счета\nСпортзал · 870 ₽ · частично" in text
    assert "Разовые цели\nПодарки друзьям · 1 500 ₽" in text
    assert "Фонды редких трат\nАптека · 1 000 ₽" in text
    assert "Доступно по конвертам\nПродукты · 2 949,50 ₽" in text
    assert "Резерв под разовые расходы\n5 000 ₽" in text
    assert "Накопления" in text or text.count("в банке") == 3
    assert "Спортзал №2" not in text
    await driver.message(OWNER, "/clean")
    assert (OWNER, message) not in transport.messages


async def test_plan_command_and_recalculation_sync_first(database, runtime, monkeypatch):
    app, transport, gateway, driver = runtime
    assert COMMANDS["plan"] == "Показать текущий план переводов"
    await driver.message(OWNER, "/start")
    pin = transport.pinned[OWNER]
    app.plans.fresh_sync.assert_awaited_once_with(app.today())
    await driver.message(OWNER, "/plan")
    assert app.plans.fresh_sync.await_count == 2
    card(transport, "Неприменённых планов нет. Все поступления распределены.")

    for key, amount in (("first-plan-income", 2_500_000), ("second-plan-income", 5_000_000)):
        gateway.items.append(transaction(key, app.today(), amount, incoming=True))
        await app.sync(app.today())
        receipt = (await records(database, raw_transactions, zenmoney_tx_id=key))[0]
        await ReviewService(database).confirm_income(receipt["id"], idempotency_key=key)
        assert not await app.plans.propose_due(app.clock())

    (first,) = await records(database, allocation_plans)
    assert first["total_income_minor"] == 2_500_000
    assert await app.plans.waterfall.apply(first["id"], idempotency_key="first-done", force=True)
    assert not await app.plans.propose_due(app.clock())
    first, latest = await records(database, allocation_plans)
    await driver.message(OWNER, "/plan")
    message_id, keyboard = card(transport, "ПОСТУПЛЕНИЕ · +50 000 ₽")
    assert [item.label for item in buttons(keyboard)] == [
        "✓ Перевёл и применил",
        "Детали по конвертам",
        "Изменить",
        "Отложить",
        "Пересчитать",
    ]
    recalculate = f"p:recalculate:{latest['id']}"
    assert buttons(keyboard)[-1].callback == recalculate
    assert first["id"] < latest["id"]
    plan_text = transport.messages[OWNER, message_id][0]
    assert "Повседневная карта · Тестовый банк" in plan_text
    assert "Шлюз + Фонды · Тестовый банк" in plan_text
    assert "Куда распределились деньги" not in plan_text
    gateway.items.append(transaction("fresh-expense", app.today(), 19_000, payee="Кафе"))

    async def failing_sync(day):
        assert day == app.today()
        raise ConnectionError

    original_recalculate = app.plans.waterfall.recalculate

    async def checked_recalculate(plan_id, *, idempotency_key):
        assert await records(database, raw_transactions, zenmoney_tx_id="fresh-expense")
        return await original_recalculate(plan_id, idempotency_key=idempotency_key)

    monkeypatch.setattr(app.plans, "sync", failing_sync)
    monkeypatch.setattr(app.plans.waterfall, "recalculate", checked_recalculate)
    failed = await driver.callback(OWNER, message_id, recalculate)
    assert (
        "answer",
        failed,
        "Синхронизация недоступна. Повторите пересчёт позже",
    ) in transport.calls
    assert [plan["status"] for plan in await records(database, allocation_plans)] == [
        "applied",
        "proposed",
    ]

    monkeypatch.setattr(app.plans, "sync", app.sync)
    await driver.callback(OWNER, message_id, recalculate)
    _, superseded, replacement = await records(database, allocation_plans)
    assert superseded["status"] == "superseded"
    assert (
        replacement["status"] == "proposed" and replacement["basis"]["supersedes"] == latest["id"]
    )
    assert buttons(transport.messages[OWNER, message_id][1])[-1].callback == (
        f"p:recalculate:{replacement['id']}"
    )
    assert transport.pinned[OWNER] == pin
    assert "Разобрать операций в чате: 1" in transport.messages[OWNER, pin][0]


async def test_partial_plan_refreshes_and_can_be_force_applied(database, runtime, monkeypatch):
    app, transport, gateway, driver = runtime
    app.clock = lambda: datetime(2026, 12, 3, 10, tzinfo=UTC)
    day = app.today()
    list_accounts = gateway.list_accounts

    async def accounts_with_credit_debt():
        return [
            replace(account, balance_minor=-30_050)
            if account.external_id == CREDIT_CARD
            else account
            for account in await list_accounts()
        ]

    monkeypatch.setattr(gateway, "list_accounts", accounts_with_credit_debt)
    incoming = transaction("partial-plan-income", day, 2_500_000, incoming=True)
    gateway.items = [incoming]
    await app.sync(day)
    (receipt,) = await records(database, raw_transactions, zenmoney_tx_id=incoming.external_id)
    await ReviewService(database).confirm_income(
        receipt["id"], idempotency_key="partial-plan-confirm"
    )
    plan_id = await app.plans.waterfall.propose(
        [receipt["id"]], as_of=day, idempotency_key="partial-plan-propose"
    )
    (plan,) = await records(database, allocation_plans, id=plan_id)
    daily = (await records(database, accounts, zenmoney_account_id=DAILY))[0]["id"]
    credit = (await records(database, accounts, zenmoney_account_id=CREDIT_CARD))[0]["id"]
    destinations = {move["account_to_id"]: move for move in plan["transfer_summary"]["transfers"]}
    assert set(destinations) == {credit, daily}
    assert destinations[credit]["amount_minor"] == 30_050

    def transfer(key, origin, destination, amount, *, hold=False):
        return replace(
            incoming,
            external_id=key,
            expense_account_id=origin,
            income_account_id=destination,
            expense_minor=amount,
            income_minor=amount,
            is_hold=hold,
            raw={"id": key},
        )

    first_leg = transfer("partial-plan-leg-1", SHARED, TRANSIT, 30_050)
    second_leg = transfer("partial-plan-leg-2", TRANSIT, CREDIT_CARD, 30_050)
    gateway.items += [first_leg, second_leg]
    await app.sync(day)
    async with database.transaction() as repo:
        await repo.update(envelopes, envelopes.c.slug == "groceries", monthly_plan_minor=2_212_300)

    await driver.message(OWNER, "/plan")
    message, _ = card(transport, "ПОСТУПЛЕНИЕ · +25 000 ₽")
    await driver.callback(OWNER, message, f"p:apply:{plan_id}")
    rendered, keyboard = transport.messages[OWNER, message]
    assert "Найдено переводов: 1 из 2" in rendered
    assert f"✓ Найден перевод (через Счёт {TRANSIT[-8:]} · Тестовый банк) · 300,50 ₽" in rendered
    assert [button.label for button in buttons(keyboard)] == [
        "✓ Я всё перевёл, применить план",
        "Пересчитать",
        "Проверить переводы",
        "Детали по конвертам",
    ]

    pending_transfer = transfer(
        "partial-plan-pending", SHARED, DAILY, destinations[daily]["amount_minor"], hold=True
    )
    gateway.items.append(pending_transfer)

    async def refresh(as_of):
        await app.sync(as_of)
        return True

    fresh_sync = AsyncMock(side_effect=refresh)
    monkeypatch.setattr(app.plans, "fresh_sync", fresh_sync)
    assert not await records(
        database, raw_transactions, zenmoney_tx_id=pending_transfer.external_id
    )
    await driver.callback(OWNER, message, f"p:check:{plan_id}")
    fresh_sync.assert_awaited_once_with(day)
    assert await records(database, raw_transactions, zenmoney_tx_id=pending_transfer.external_id)
    assert "Найдено переводов: 1 из 2" in transport.messages[OWNER, message][0]

    fresh_sync.side_effect = None
    fresh_sync.return_value = False
    await driver.callback(OWNER, message, f"p:check:{plan_id}")
    assert "показаны последние данные" in transport.messages[OWNER, message][0]
    applied = await driver.callback(OWNER, message, f"p:force_apply:{plan_id}")
    assert ("answer", applied, "✓ План применён") in transport.calls
    assert (OWNER, message) not in transport.messages
    (record,) = await records(database, allocation_plans, id=plan_id)
    assert record["status"] == "applied"
    (application,) = await records(database, audit_log, action="apply_plan")
    assert application["after_state"]["force_applied"] is True
    transfer_ids = {
        row["id"]
        for row in await records(database, raw_transactions)
        if row["zenmoney_tx_id"] in (first_leg.external_id, second_leg.external_id)
    }
    assert set(application["after_state"]["bank_transfer_raw_ids"]) == transfer_ids


@pytest.mark.parametrize(
    ("source_slug", "source_name", "arrival_day", "amount"),
    (("stipend", "Стипендия", 1, 2_500_000), ("rent_income", "Аренда", 17, 4_000_000)),
)
async def test_income_choice_replaces_monthly_forecast_and_teaches_the_next_card(
    database, runtime, source_slug, source_name, arrival_day, amount
):
    app, transport, gateway, driver = runtime
    app.clock = lambda: datetime(2026, 12, arrival_day, 9, tzinfo=UTC)
    day = app.today()
    sources = await records(database, income_sources, slug=source_slug)
    assert sources[0]["match_criteria"] == {}
    source_id = sources[0]["id"]
    current_key = f"income:{source_id}:2026-12"
    budget = BudgetReadService(database, today=app.today)

    async def current_events():
        return [
            event
            for window in (await budget.timeline())["windows"]
            for event in window["events"]
            if event["id"] == current_key
        ]

    payer = f"Плательщик · {source_name}"
    gateway.items = [transaction("first-income", day, amount, incoming=True, payee=payer)]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    original, keyboard = card(transport, "Поступление")
    initial = next(button for button in buttons(keyboard) if button.label == "Доход → Водопад")
    await driver.callback(OWNER, original, initial.callback)
    row = (await records(database, raw_transactions, zenmoney_tx_id="first-income"))[0]
    assert row["review_status"] == "pending_review" and row["income_source_id"] is None
    (expected,) = await current_events()
    assert expected["status"] == "expected"

    picker, keyboard = card(transport, "Источник дохода")
    choice = next(button for button in buttons(keyboard) if button.label == source_name)
    await driver.callback(OWNER, picker, choice.callback)
    row = (await records(database, raw_transactions, id=row["id"]))[0]
    assert row["review_status"] == "confirmed" and row["income_source_id"] == source_id
    (actual,) = await current_events()
    assert actual["paid"] and actual["date"] == day.isoformat()
    assert actual["amount_minor"] == amount
    async with database.transaction() as repo:
        forecast = await read_cashflow_snapshot(repo, day)
    (period_income,) = [
        income
        for income in forecast.expected_income
        if income.source_id == source_id and income.year_month == "2026-12"
    ]
    assert period_income.is_confirmed

    app.clock = lambda: datetime(2027, 1, arrival_day + 1, 9, tzinfo=UTC)
    day = app.today()
    gateway.items = [
        transaction("second-income", day, amount, incoming=True, payee=payer),
        transaction("different-payer", day, amount + 100, incoming=True, payee="Другой плательщик"),
    ]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    learned = (await records(database, raw_transactions, zenmoney_tx_id="second-income"))[0]
    assert learned["review_status"] == "pending_review" and learned["income_source_id"] == source_id
    different = (await records(database, raw_transactions, zenmoney_tx_id="different-payer"))[0]
    assert different["income_source_id"] is None
    current, keyboard = card(transport, "Поступление ·")
    if f"✓ Доход: {source_name}" not in [b.label for b in buttons(keyboard)]:
        skip = next(b.callback for b in buttons(keyboard) if b.label == "Пропустить пока")
        await driver.callback(OWNER, current, skip)
    learned_card = next(
        (message_id, keyboard)
        for (chat, message_id), (_, keyboard) in transport.messages.items()
        if chat == OWNER and f"✓ Доход: {source_name}" in [b.label for b in buttons(keyboard)]
    )
    message, keyboard = learned_card
    actions = {button.label: button.callback for button in buttons(keyboard)}
    assert "Другой источник" in actions
    app.plans.group_delay = timedelta(minutes=2)
    if source_slug == "rent_income":
        await driver.callback(OWNER, message, actions["Другой источник"])
        picker, keyboard = card(transport, "Источник дохода")
        choice = next(
            button.callback for button in buttons(keyboard) if button.label == source_name
        )
        callback_id = await driver.callback(OWNER, picker, choice)
    else:
        callback_id = await driver.callback(OWNER, message, actions[f"✓ Доход: {source_name}"])
    assert transport.calls[-1] == ("answer", callback_id, "Доход учтён · план Водопада через 2 мин")
    assert (await records(database, raw_transactions, id=learned["id"]))[0][
        "review_status"
    ] == "confirmed"

    # Separate instalments may belong to the same source. They must settle one forecast event.
    await ReviewService(database).confirm_income(
        different["id"], idempotency_key="extra-instalment", income_source_id=source_id
    )
    async with database.transaction() as repo:
        forecast = await read_cashflow_snapshot(repo, day)
    (period_income,) = [
        income
        for income in forecast.expected_income
        if income.source_id == source_id and income.year_month == "2027-01"
    ]
    assert period_income.is_confirmed


async def test_overlapping_income_sources_with_equal_evidence_require_a_choice(database, runtime):
    app, transport, gateway, driver = runtime
    app.clock = lambda: datetime(2026, 12, 2, 9, tzinfo=UTC)
    evidence = [("old-stipend", "stipend"), ("old-advance", "salary_advance")]
    gateway.items = [
        transaction(key, app.today(), 2_500_000, incoming=True, payee="Один отправитель")
        for key, _ in evidence
    ]
    await driver.message(OWNER, "/sync")
    review = ReviewService(database)
    for key, slug in evidence:
        raw_id = (await records(database, raw_transactions, zenmoney_tx_id=key))[0]["id"]
        source_id = (await records(database, income_sources, slug=slug))[0]["id"]
        await review.confirm_income(raw_id, income_source_id=source_id, idempotency_key=key)

    app.clock = lambda: datetime(2027, 1, 2, 9, tzinfo=UTC)
    gateway.items = [
        transaction(
            "ambiguous-income", app.today(), 2_500_000, incoming=True, payee="Один отправитель"
        )
    ]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    row = (await records(database, raw_transactions, zenmoney_tx_id="ambiguous-income"))[0]
    assert row["review_status"] == "pending_review" and row["income_source_id"] is None
    _, keyboard = card(transport, "Поступление · +25 000 ₽")
    assert "Доход → Водопад" in [b.label for b in buttons(keyboard)]


async def test_cleanup_advances_in_place_without_offer_for_learned_merchant(database, runtime):
    app, transport, gateway, driver = runtime
    gateway.items = [
        transaction(f"coffee-{i}", app.today(), (200 + i) * 100, payee="Обычная кофейня")
        for i in range(3)
    ]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()

    async def confirm(index):
        message, _ = card(transport, f"Списание · {200 + index} ₽")
        await driver.message(OWNER, "Кафе и рестораны", reply=message)
        return message

    first = await confirm(0)
    assert "Списание · 201 ₽" in transport.messages[OWNER, first][0]
    rules = await records(database, merchant_rules, pattern="обычная кофейня")
    assert rules[0]["confirmed_count"] == 1
    second = await confirm(1)
    assert second == first
    assert "Списание · 202 ₽" in transport.messages[OWNER, second][0]
    assert (await records(database, merchant_rules, id=rules[0]["id"]))[0]["confirmed_count"] == 2
    third = await confirm(2)
    assert third == first
    assert (OWNER, third) not in transport.messages
    assert (await records(database, merchant_rules, id=rules[0]["id"]))[0]["confirmed_count"] == 3


@pytest.mark.parametrize(
    ("account", "category", "section", "target"),
    [
        (SHARED, "Досуг", None, "на Шлюз"),
        (DAILY, "Здоровье", "Обязательные · счета", "на карту"),
    ],
)
async def test_review_confirmation_explains_return_between_accounts(
    runtime, account, category, section, target
):
    app, transport, gateway, driver = runtime
    app.clock = lambda: datetime(2026, 12, 6, 9, tzinfo=UTC)
    gateway.items.append(
        replace(
            transaction("other-account", app.today(), 52_000, payee="Оплата"),
            expense_account_id=account,
        )
    )
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    message, keyboard = card(transport, "Списание · 520 ₽")
    choose = next(
        button.callback for button in buttons(keyboard) if button.label == "Выбрать категорию"
    )
    await driver.callback(OWNER, message, choose)
    if section:
        keyboard = transport.messages[OWNER, message][1]
        select_section = next(
            button.callback for button in buttons(keyboard) if button.label.startswith(section)
        )
        await driver.callback(OWNER, message, select_section)
    keyboard = transport.messages[OWNER, message][1]
    confirm = next(button.callback for button in buttons(keyboard) if button.label == category)
    acknowledged = await driver.callback(OWNER, message, confirm)
    assert (
        "answer",
        acknowledged,
        f"Записано · {category} · вернуть 520 ₽ {target}",
    ) in transport.calls
    assert (OWNER, message) not in transport.messages


async def test_later_prediction_updates_the_same_card_and_preserves_stale_guard(database, runtime):
    app, transport, gateway, driver = runtime
    day = app.today()
    gateway.items = [transaction("hold", day, 32_000, hold=True, payee="Магазин")]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    message_id, keyboard = card(transport, "Списание · 320 ₽")
    stale = next(button.callback for button in buttons(keyboard) if button.label == "Не учитывать")
    raw_id = (await records(database, raw_transactions, zenmoney_tx_id="hold"))[0]["id"]
    async with database.transaction() as repo:
        category = await repo.get(envelopes, slug="groceries")
        await repo.insert(
            classification_events,
            raw_tx_id=raw_id,
            predicted_envelope_id=category["id"],
            prediction_source="llm",
            confidence="0.94",
            chosen_action="prediction",
        )
    await app.dispatch_pending()
    assert card(transport, "Списание · 320 ₽")[0] == message_id
    assert "Предложение:" not in transport.messages[OWNER, message_id][0]
    gateway.items = [transaction("hold", day, 44_000, payee="Магазин")]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    assert card(transport, "Списание · 440 ₽")[0] == message_id
    attempt = await driver.callback(OWNER, message_id, stale)
    event = (await records(database, telegram_callbacks, callback_query_id=attempt))[0]
    assert event["handled_result"] == "invalid"
    assert (await records(database, raw_transactions, id=raw_id))[0][
        "review_status"
    ] == "pending_review"


async def test_bill_amount_suggests_half_then_remaining_health_payment(database, runtime):
    app, transport, gateway, driver = runtime
    app.enrich_after_sync = None
    app.clock = lambda: datetime(2026, 12, 5, 9, tzinfo=UTC)
    health = (await records(database, envelopes, slug="health_fixed"))[0]
    await driver.message(OWNER, "/start")
    for index, payee in enumerate(("Клиника", "Медицинский центр"), start=1):
        external_id = f"health-payment-{index}"
        gateway.items.append(transaction(external_id, app.today(), 300_000, payee=payee))
        await driver.message(OWNER, "/sync")
        await app.dispatch_pending()
        message, keyboard = card(transport, "Списание · 3 000 ₽")
        raw = (await records(database, raw_transactions, zenmoney_tx_id=external_id))[0]
        predictions = await records(database, classification_events, raw_tx_id=raw["id"])
        assert [
            (item["prediction_source"], item["predicted_envelope_id"]) for item in predictions
        ] == [("bill_amount", health["id"])]
        assert raw["review_status"] == "pending_review"
        assert not await records(database, ledger_entries, raw_tx_id=raw["id"])
        assert "Предложение:" not in transport.messages[OWNER, message][0]
        confirm = next(
            button.callback for button in buttons(keyboard) if button.label == "✓ Здоровье"
        )
        await driver.callback(OWNER, message, confirm)
        postings = await records(
            database, ledger_entries, raw_tx_id=raw["id"], entry_type="expense"
        )
        assert [(entry["envelope_id"], entry["amount_minor"]) for entry in postings] == [
            (health["id"], 300_000)
        ]


async def test_new_llm_alternative_updates_the_same_already_sent_card(database, runtime):
    app, transport, gateway, driver = runtime
    gateway.items = [transaction("ambiguous", app.today(), 31_000, payee="Пекарня")]
    await driver.message(OWNER, "/sync")
    raw_id = (await records(database, raw_transactions, zenmoney_tx_id="ambiguous"))[0]["id"]
    async with database.transaction() as repo:
        category = await repo.get(envelopes, slug="groceries")
        await repo.insert(
            classification_events,
            raw_tx_id=raw_id,
            predicted_envelope_id=category["id"],
            prediction_source="history",
            confidence="0.85",
            chosen_action="prediction",
        )
    await app.dispatch_pending()
    message_id, keyboard = card(transport, "Списание · 310 ₽")
    assert "Кафе" not in [item.label for item in buttons(keyboard)]
    app.assistant.llm = FakeLLM(
        [
            Completion(
                json.dumps(
                    {
                        "suggested_envelope_slug": "cafes",
                        "top_3_alternatives": [],
                        "confidence": 70,
                        "reason": "Возможный заказ",
                    }
                )
            )
        ]
    )
    assert await app.assistant.suggest_pending(raw_id)
    await app.dispatch_pending()
    updated_id, keyboard = card(transport, "Списание · 310 ₽")
    assert updated_id == message_id
    assert "Кафе" in [item.label for item in buttons(keyboard)]
    assert "Предложение:" not in transport.messages[OWNER, message_id][0]
    assert not await app.assistant.suggest_pending(raw_id)


async def test_ai_goal_confirmation_leaves_other_draft_and_review_open(database, runtime):
    app, transport, gateway, driver = runtime
    day = app.today()
    gateway.items = [transaction("draft-reply", day, 100_000, payee="Рынок")]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    review_id, _ = card(transport, "Списание · 1 000 ₽")
    raw_id = (await records(database, raw_transactions, zenmoney_tx_id="draft-reply"))[0]["id"]
    app.assistant.llm.completions.extend(
        (
            Completion(
                calls=(
                    ToolCall(
                        "goal",
                        "propose_one_off_goal",
                        json.dumps(
                            {
                                "name": "Подарок",
                                "amount_minor": 123_000,
                                "target_month": day.strftime("%Y-%m"),
                            }
                        ),
                    ),
                    ToolCall(
                        "category",
                        "propose_tx_classification",
                        json.dumps(
                            {
                                "raw_tx_id": raw_id,
                                "envelope_slug": "groceries",
                                "split_items": None,
                            }
                        ),
                    ),
                )
            ),
            Completion("Проверьте оба предложения"),
        )
    )
    reply_id = driver.index + 1
    transport.messages[OWNER, reply_id] = ("Подарок и продукты", ())
    transport.html_messages[OWNER, reply_id] = "Подарок и продукты"
    await driver.message(OWNER, "Подарок и продукты", reply=review_id)
    draft_msg, keyboard = card(transport, "Проверьте оба")
    menu = {button.label: button.callback for button in buttons(keyboard)}
    assert set(menu) == {"✓ Создать цель", "✓ Подтвердить категорию"}
    created = await driver.callback(OWNER, draft_msg, menu["✓ Создать цель"])
    assert ("answer", created, "✓ Цель создана") in transport.calls
    assert (OWNER, review_id) in transport.messages
    assert (OWNER, reply_id) in transport.messages
    assert (await records(database, raw_transactions, id=raw_id))[0][
        "review_status"
    ] == "pending_review"
    assert len(await records(database, one_off_goals, name="Подарок")) == 1
    assert [button.label for button in buttons(transport.messages[OWNER, draft_msg][1])] == [
        "✓ Подтвердить категорию",
    ]
    await driver.callback(OWNER, draft_msg, menu["✓ Подтвердить категорию"])
    assert (OWNER, review_id) not in transport.messages
    assert (OWNER, draft_msg) not in transport.messages
    assert ("delete", OWNER, reply_id) in transport.calls
    assert (OWNER, reply_id) not in transport.messages
    assert (await records(database, raw_transactions, id=raw_id))[0]["review_status"] == "confirmed"


async def test_ai_retry_reuses_split_request_and_cleans_up_error(database, runtime, monkeypatch):
    app, transport, gateway, driver = runtime
    gateway.items = [transaction("retry-split", app.today(), 142_000, payee="Рынок")]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    review, keyboard = card(transport, "Списание · 1 420 ₽")
    await driver.callback(
        OWNER, review, next(b.callback for b in buttons(keyboard) if b.label == "Разделить сумму")
    )
    split, _ = card(transport, "Как разделить сумму?")
    raw_id = (await records(database, raw_transactions, zenmoney_tx_id="retry-split"))[0]["id"]
    app.assistant.llm.completions.extend(
        [
            AiUnavailable("test outage"),
            Completion(),
            Completion(
                calls=(
                    ToolCall(
                        "split",
                        "propose_tx_classification",
                        json.dumps(
                            {
                                "raw_tx_id": raw_id,
                                "split_items": [
                                    {"envelope_slug": "groceries", "amount_minor": 112_000},
                                    {"envelope_slug": "cafes", "amount_minor": 30_000},
                                ],
                            }
                        ),
                    ),
                )
            ),
            Completion("Проверьте разбиение"),
        ]
    )
    prompt = "Распредели 1120 на продукты и 300 на кафе"
    await driver.message(OWNER, prompt, reply=split)
    error_message, keyboard = card(transport, UNAVAILABLE_REPLY)
    (initial,) = buttons(keyboard)
    assert initial.label == "↻ Повторить"
    assert initial.callback.startswith("ai:retry:")

    await driver.callback(OWNER, error_message, initial.callback)
    same_message, keyboard = card(transport, NO_RESULT_REPLY)
    assert same_message == error_message
    (retry,) = buttons(keyboard)
    assert retry.label == initial.label and retry.callback != initial.callback
    assert all(text != UNAVAILABLE_REPLY for text, _ in transport.messages.values())
    stale = await driver.callback(OWNER, error_message, initial.callback)
    assert ("answer", stale, "Кнопка устарела") in transport.calls

    started = asyncio.Event()
    resume = asyncio.Event()
    retry_answer = app.assistant.retry_answer

    async def delayed_retry(*args, **kwargs):
        started.set()
        await resume.wait()
        return await retry_answer(*args, **kwargs)

    monkeypatch.setattr(app.assistant, "retry_answer", delayed_retry)
    running = asyncio.create_task(driver.callback(OWNER, error_message, retry.callback))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        duplicate = await asyncio.wait_for(
            driver.callback(OWNER, error_message, retry.callback), timeout=5
        )
        assert ("answer", duplicate, "Повторяю запрос…") in transport.calls
    finally:
        resume.set()
        await running

    assert (OWNER, error_message) not in transport.messages
    assert ("delete", OWNER, error_message) in transport.calls
    answer, keyboard = card(transport, "Проверьте разбиение")
    (draft,) = buttons(keyboard)
    assert draft.label == "✓ Подтвердить категорию"
    attempts = await records(database, ai_interactions, session_id=app.session(OWNER))
    assert len(attempts) == 3
    assert len({item["telegram_message_id"] for item in attempts}) == 1
    for attempt in attempts:
        data = json.loads(attempt["user_prompt"])
        assert data["request"] == prompt
        assert data["operation"]["raw_tx_id"] == raw_id
        assert data["operation"]["require_split"]
    assert [
        turn["content"] for turn in await app.assistant._recent_dialogue(app.session(OWNER))
    ] == [
        prompt,
        "Проверьте разбиение",
    ]
    await driver.callback(OWNER, answer, draft.callback)
    assert (await records(database, raw_transactions, id=raw_id))[0]["review_status"] == "split"


async def test_dashboard_updates_when_codex_token_enters_warning_window(runtime):
    app, transport, _, driver = runtime
    now = telegram_now().replace(hour=9, minute=0, second=0)
    expiry = now + timedelta(hours=48, seconds=5)
    app.clock = lambda: now
    app.dashboard.token_expires_at = lambda: expiry

    await driver.message(OWNER, "/start")
    pinned = transport.pinned[OWNER]
    assert "токен Codex" not in transport.messages[OWNER, pinned][0]

    await app.dispatch_pending()
    now += timedelta(seconds=10)
    await app.dispatch_pending()
    assert "Обновить токен Codex" in transport.messages[OWNER, pinned][0]

    before = len(transport.calls)
    await app.dispatch_pending()
    assert len(transport.calls) == before


async def test_ai_goal_only_draft_disappears_after_confirmation(database, runtime):
    app, transport, _, driver = runtime
    await driver.message(OWNER, "/start")
    app.assistant.llm.completions.extend(
        (
            Completion(
                calls=(
                    ToolCall(
                        "goal",
                        "propose_one_off_goal",
                        json.dumps(
                            {
                                "name": "Резерв на ремонт",
                                "amount_minor": 123_000,
                                "target_month": app.today().strftime("%Y-%m"),
                            }
                        ),
                    ),
                ),
            ),
            Completion("Проверьте предложение"),
        )
    )
    await driver.message(OWNER, "Создай цель на ремонт")
    message, keyboard = card(transport, "Проверьте предложение")
    created = await driver.callback(OWNER, message, buttons(keyboard)[0].callback)
    assert ("answer", created, "✓ Цель создана") in transport.calls
    assert (OWNER, message) not in transport.messages
    assert len(await records(database, one_off_goals, name="Резерв на ремонт")) == 1


async def test_restore_missing_pin_without_reposting(runtime):
    app, transport, _, driver = runtime
    await driver.message(OWNER, "/start")
    expected = transport.pinned.pop(OWNER)
    app.pin_checked_at.clear()
    await app.dispatch_pending()
    assert transport.pinned[OWNER] == expected
    transport.pinned[OWNER] = 99999
    app.pin_checked_at.clear()
    await app.dispatch_pending()
    assert transport.pinned[OWNER] == 99999


@pytest.mark.parametrize("voice", [True, False])
async def test_correction_opens_last_without_touching_pending(database, runtime, voice):
    app, transport, gateway, driver = runtime
    gateway.items = [
        transaction("classified", app.today(), 111300, payee="Перевод"),
        transaction("other", app.today(), 5999, payee="Магазин"),
    ]
    await driver.message(OWNER, "/sync")
    (row,) = await records(database, raw_transactions, zenmoney_tx_id="classified")
    (env,) = await records(database, envelopes, slug="groceries")
    await app.reviews.review.confirm(
        row["id"], {env["id"]: 111300}, idempotency_key="previous", actor_user_id=OWNER
    )
    if voice:
        app.assistant.stt = FakeSTT(
            "Я записал в категорию продукты перевод 1113 рублей, но это не на продукты, а на кафе и рестораны."
        )
        transport.files["fix"] = b"voice"
        await driver.message(OWNER, voice="fix")
    else:
        await driver.message(OWNER, "Неправильно выбрал категорию")
    _, keyboard = card(transport, "Последние операции")
    assert any(b.callback == f"last:{row['id']}" for b in buttons(keyboard))
    assert len(await records(database, ledger_entries, raw_tx_id=row["id"])) == 1
    (other,) = await records(database, raw_transactions, zenmoney_tx_id="other")
    assert other["review_status"] == "pending_review"


async def test_voice_recognition_retries_and_does_not_block_commands(runtime):
    app, transport, _, driver = runtime
    app.background_answers = True
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked(*args):
        started.set()
        await release.wait()
        return "Ошибся категорией"

    app.assistant.stt.transcribe = blocked
    transport.download = AsyncMock(side_effect=[TimeoutError(), b"voice"])
    await driver.message(OWNER, voice="retry")
    await asyncio.wait_for(started.wait(), 3)
    try:
        await asyncio.wait_for(driver.message(OWNER, "/help"), 3)
        card(transport, "Справка")
    finally:
        release.set()
        await asyncio.wait_for(app.voices[OWNER], 3)
    assert transport.download.await_count == 2
    card(transport, "Разобранных операций пока нет")
    assert not app.voices


async def test_voice_unavailable_gives_recovery_path(runtime):
    app, transport, _, driver = runtime
    app.assistant.stt = None
    await driver.message(OWNER, voice="disabled")
    assert any(
        "/last" in text and "не настроены" in text for text, _ in transport.messages.values()
    )


async def test_daily_purchase_preview_edit_stale_and_confirm(database, runtime):
    app, transport, gateway, driver = runtime
    day = app.today()
    gateway.items = [transaction("bath", day, 280000, payee="Баня", hold=True)]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    review, _ = card(transport, "Списание · 2 800 ₽")
    raw_id = (await records(database, raw_transactions, zenmoney_tx_id="bath"))[0]["id"]
    ids = {e["slug"]: e["id"] for e in await records(database, envelopes)}

    async def fund(parts):
        async with database.transaction() as repo:
            await ensure_states(repo, [month_key(day)])
            event = await audit(repo, actor="user", entity_type="test", entity_id=1, action="fund")
            await write_postings(
                repo,
                [Posting("allocation", v, ids[k]) for k, v in parts.items()],
                audit_id=event,
                day=day,
            )

    await fund({"leisure": 62903, "cafes": 150000, "household": 90000})
    app.assistant.llm.completions.extend(
        [
            Completion(
                calls=(
                    ToolCall(
                        "cat",
                        "propose_tx_classification",
                        json.dumps(
                            {"raw_tx_id": raw_id, "envelope_slug": "leisure", "split_items": None}
                        ),
                    ),
                )
            ),
            Completion("Предлагаю досуг"),
        ]
    )
    await driver.message(OWNER, "Баня была", reply=review)
    msg, _ = card(transport, "Предлагаю досуг")
    await app.refresh_dashboards(review_queue=True)

    def choice(prefix):
        return next(
            b.callback
            for b in buttons(transport.messages[OWNER, msg][1])
            if b.label.startswith(prefix)
        )

    assert "Для дома" not in transport.messages[OWNER, msg][0]
    await driver.callback(OWNER, msg, choice("Изменить суммы"))
    assert "Ответьте на карточку" in transport.messages[OWNER, msg][0]
    await driver.message(OWNER, "Кафе и рестораны = 1400\nДля дома = 770,97", reply=msg)
    assert "полностью" in transport.messages[OWNER, msg][0]
    await fund({"cafes": 1})
    await driver.callback(OWNER, msg, choice("Записать и покрыть"))
    assert (await records(database, raw_transactions, id=raw_id))[0][
        "review_status"
    ] == "pending_review"
    await driver.callback(OWNER, msg, choice("Пересчитать"))
    await driver.message(OWNER, "Кафе и рестораны = 1400\nДля дома = 770,97", reply=msg)
    button = choice("Записать и покрыть")
    await driver.callback(OWNER, msg, button)
    await driver.callback(OWNER, msg, button)
    assert (OWNER, msg) not in transport.messages and (OWNER, review) not in transport.messages
    entries = await records(database, ledger_entries, raw_tx_id=raw_id, entry_type="expense")
    assert [(e["envelope_id"], e["amount_minor"]) for e in entries] == [(ids["leisure"], 280000)]
    plan = await BudgetReadService(database, lambda: day).plan()
    balances = {e["slug"]: e["available_minor"] for e in plan["envelopes"]}
    assert [balances[k] for k in ("leisure", "cafes", "household")] == [0, 10001, 12903]


async def test_daily_preview_plain_records_only_the_expense(database, runtime):
    app, transport, gateway, driver = runtime
    day = app.today()
    gateway.items = [transaction("plain", day, 50000, payee="Баня")]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    review, _ = card(transport, "Списание · 500 ₽")
    ids = {e["slug"]: e["id"] for e in await records(database, envelopes)}
    async with database.transaction() as repo:
        await ensure_states(repo, [month_key(day)])
        event = await audit(repo, actor="user", entity_type="test", entity_id=1, action="fund")
        await write_postings(
            repo, [Posting("allocation", 50000, ids["cafes"])], audit_id=event, day=day
        )

    async def click(label):
        await driver.callback(
            OWNER,
            review,
            next(
                b.callback
                for b in buttons(transport.messages[OWNER, review][1])
                if b.label == label
            ),
        )

    await click("Выбрать категорию")
    await click("Досуг")
    await app.refresh_dashboards(review_queue=True)
    assert "полностью" in transport.messages[OWNER, review][0]
    assert (await records(database, raw_transactions, zenmoney_tx_id="plain"))[0][
        "review_status"
    ] == "pending_review"
    await click("Записать без покрытия")
    plan = await BudgetReadService(database, lambda: day).plan()
    balances = {e["slug"]: e["available_minor"] for e in plan["envelopes"]}
    assert balances["cafes"] == 50000 and balances["leisure"] == -50000
    assert (OWNER, review) not in transport.messages
