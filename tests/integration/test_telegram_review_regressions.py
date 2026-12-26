import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import test_telegram_e2e
from sqlalchemy.exc import SQLAlchemyError
from test_telegram_e2e import (
    OWNER,
    buttons,
    card,
    records,
    transaction,
)

from app.application.ledger_store import audit, ensure_states, write_postings
from app.application.llm_ports import Completion, ToolCall
from app.domain.ledger import Posting
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    ai_interactions,
    allocation_plans,
    audit_log,
    budget_periods,
    envelope_period_state,
    envelopes,
    ledger_entries,
    raw_transactions,
    telegram_messages,
)
from app.interfaces.telegram.transport import MessageCannotDelete
from tests.budget_fixtures import DAILY, SHARED

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime


def offer_category(raw_id, slug):
    return Completion(
        calls=(
            ToolCall(
                "classification",
                "propose_tx_classification",
                json.dumps({"raw_tx_id": raw_id, "envelope_slug": slug, "split_items": None}),
            ),
        )
    )


@pytest.mark.parametrize("reply_to_card", [False, True])
async def test_plain_message_classification_binds_unique_or_explicit_pending(
    database, runtime, reply_to_card
):
    app, transport, gateway, driver = runtime
    gateway.items = [transaction("plain-one", app.today(), 100_000, payee="Рынок")]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    first, _ = card(transport, "Списание · 1 000 ₽")
    raw = (await records(database, raw_transactions, zenmoney_tx_id="plain-one"))[0]
    app.assistant.llm.completions.extend((offer_category(raw["id"], "groceries"),))
    await driver.message(OWNER, "Это покупка продуктов")
    draft, keyboard = card(transport, "Проверьте категорию")
    assert (await records(database, raw_transactions, id=raw["id"]))[0][
        "review_status"
    ] == "pending_review"
    inbound = (await records(database, telegram_messages, text_content="Это покупка продуктов"))[0]
    assert inbound["related_raw_tx_id"] == raw["id"]
    assert buttons(keyboard)[0].label == "✓ Подтвердить категорию"
    await driver.callback(OWNER, draft, buttons(keyboard)[0].callback)
    assert (OWNER, first) not in transport.messages
    assert (await records(database, raw_transactions, id=raw["id"]))[0][
        "review_status"
    ] == "confirmed"

    gateway.items.extend(
        [
            transaction("plain-two", app.today(), 45_000, payee="Зоомагазин"),
            transaction("plain-three", app.today(), 33_000, payee="Аптека"),
        ]
    )
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    raw = (await records(database, raw_transactions, zenmoney_tx_id="plain-two"))[0]
    before = len(await records(database, ai_interactions))
    request = driver.index + 1
    content = "Положи в продукты"
    transport.messages[OWNER, request] = (content, ())
    transport.html_messages[OWNER, request] = content
    await driver.message(OWNER, content)
    clarification, _ = card(transport, "Ответьте на нужную карточку")
    assert len(await records(database, ai_interactions)) == before
    app.assistant.llm.completions.extend((offer_category(raw["id"], "groceries"),))
    if reply_to_card:
        original = await app.reviews.show(OWNER, raw["id"], app.today())
        await driver.message(OWNER, "Перенеси в продукты", reply=original)
    else:
        await driver.message(OWNER, f"Операция #{raw['id']} — продукты")
    draft, keyboard = card(transport, "Проверьте категорию")
    assert (OWNER, request) in transport.messages
    assert (OWNER, clarification) in transport.messages
    await driver.callback(OWNER, draft, buttons(keyboard)[0].callback)
    assert ("delete", OWNER, request) in transport.calls
    assert ("delete", OWNER, clarification) in transport.calls
    assert (await records(database, raw_transactions, id=raw["id"]))[0][
        "review_status"
    ] == "confirmed"
    unclassified = (await records(database, raw_transactions, zenmoney_tx_id="plain-three"))[0]
    assert unclassified["review_status"] == "pending_review"

    await driver.message(OWNER, "Покажи снимок бюджета")
    inbound = (await records(database, telegram_messages, text_content="Покажи снимок бюджета"))[0]
    assert inbound["related_raw_tx_id"] is None
    ai = (await records(database, ai_interactions, telegram_message_id=inbound["id"]))[0]
    assert ai["tool_results"][0]["name"] == "get_budget_snapshot"


async def test_split_prompt_rejects_single_part_in_exact_text_and_llm(database, runtime):
    app, transport, gateway, driver = runtime
    gateway.items = [transaction("one-part", app.today(), 100_000, payee="Рынок")]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    message, keyboard = card(transport, "Списание · 1 000 ₽")
    await driver.callback(
        OWNER,
        message,
        next(button.callback for button in buttons(keyboard) if button.label == "Разделить сумму"),
    )
    prompt, _ = card(transport, "Как разделить сумму?")
    raw = (await records(database, raw_transactions, zenmoney_tx_id="one-part"))[0]
    for reply in ("Продукты", "Продукты = 1 000"):
        await driver.message(OWNER, reply, reply=prompt)
        card(transport, "Нужно минимум две категории")
        assert not await records(database, ledger_entries, raw_tx_id=raw["id"])

    app.assistant.llm.completions.extend((offer_category(raw["id"], "groceries"),))
    await driver.message(OWNER, "Всю сумму на продукты", reply=prompt)
    assert not any(
        button.label == "✓ Подтвердить категорию"
        for _, keyboard in transport.messages.values()
        for button in buttons(keyboard)
    )
    assert (await records(database, raw_transactions, id=raw["id"]))[0][
        "review_status"
    ] == "pending_review"


async def test_stale_waterfall_recalculated_in_same_message(database, runtime):
    app, transport, gateway, driver = runtime
    gateway.items = [
        transaction("recalc-receipt", app.today(), 8_000_000, incoming=True, payee="Аванс")
    ]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    receipt, keyboard = card(transport, "Поступление · +80 000 ₽")
    confirm = next(
        button.callback for button in buttons(keyboard) if button.label == "Доход → Водопад"
    )
    await driver.callback(OWNER, receipt, confirm)
    picker, sources = card(transport, "Источник дохода")
    advance = next(button.callback for button in buttons(sources) if button.label == "Аванс")
    await driver.callback(OWNER, picker, advance)
    await app.dispatch_pending()
    message, keyboard = card(transport, "ПОСТУПЛЕНИЕ · +80 000 ₽")
    first = (await records(database, allocation_plans))[0]
    actions = {button.label: button.callback for button in buttons(keyboard)}
    await driver.callback(OWNER, message, actions["Детали по конвертам"])
    details, _ = card(transport, "Распределение до")
    async with database.transaction() as repo:
        await repo.update(envelopes, envelopes.c.slug == "groceries", monthly_plan_minor=2_212_300)
    await driver.callback(OWNER, message, actions["✓ Перевёл и применил"])
    assert not await records(database, audit_log, action="apply_plan")
    await driver.callback(OWNER, message, actions["Пересчитать"])
    second_message, keyboard = card(transport, "ПОСТУПЛЕНИЕ · +80 000 ₽")
    assert second_message == message
    original, replacement = await records(database, allocation_plans)
    assert original["status"] == "superseded"
    assert replacement["basis"]["supersedes"] == first["id"]
    assert replacement["trigger_raw_tx_ids"] == first["trigger_raw_tx_ids"]
    assert replacement["basis"]["fingerprint"] != original["basis"]["fingerprint"]
    await app.dispatch_pending()
    apply = next(
        button.callback for button in buttons(keyboard) if button.label == "✓ Перевёл и применил"
    )
    await driver.callback(OWNER, message, apply)
    assert all((OWNER, item) not in transport.messages for item in (message, details))
    assert len(await records(database, audit_log, action="apply_plan")) == 1
    assert (
        sum(call[0] == "send" and call[3].startswith("ПОСТУПЛЕНИЕ") for call in transport.calls)
        == 1
    )


@pytest.mark.parametrize("auto_reconcile", [False, True])
async def test_stale_waterfall_checks_real_transfers_without_proposing_duplicates(
    database, runtime, monkeypatch, auto_reconcile
):
    app, transport, gateway, driver = runtime
    next_month = datetime.now(UTC).replace(day=28) + timedelta(days=4)
    app.clock = lambda: next_month.replace(day=2, hour=10)
    incoming = transaction("reconcile-receipt", app.today(), 80_000_000, incoming=True)
    gateway.items = [incoming]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    receipt, keyboard = card(transport, "Поступление · +800 000 ₽")
    confirm = next(
        button.callback for button in buttons(keyboard) if button.label == "Доход → Водопад"
    )
    await driver.callback(OWNER, receipt, confirm)
    picker, sources = card(transport, "Источник дохода")
    irregular = next(
        button.callback for button in buttons(sources) if button.label == "Другой доход"
    )
    await driver.callback(OWNER, picker, irregular)
    await app.dispatch_pending()
    message, keyboard = card(transport, "ПОСТУПЛЕНИЕ · +800 000 ₽")
    actions = {button.label: button.callback for button in buttons(keyboard)}
    await driver.callback(OWNER, message, actions["Детали по конвертам"])
    details, _ = card(transport, "Распределение до")
    await driver.callback(OWNER, message, actions["Изменить"])
    change, _ = card(transport, "Ответьте строками")
    details_html = transport.html_messages[OWNER, details]
    assert "<b>Обязательные счета</b>" in details_html
    assert "<b>Повседневные конверты</b>" in details_html
    assert "<b>Фонды редких трат</b>" in details_html
    assert "<b>Накопления</b>" in details_html
    assert "#" not in details_html
    assert any(line.startswith("#") for line in transport.messages[OWNER, change][0].splitlines())
    apply = next(
        button.callback for button in buttons(keyboard) if button.label == "✓ Перевёл и применил"
    )
    plan = (await records(database, allocation_plans))[0]
    external_ids = {
        row["id"]: row["zenmoney_account_id"] for row in await records(database, accounts)
    }
    transfers = [
        replace(
            incoming,
            external_id=f"reconcile-transfer-{index}",
            expense_account_id=external_ids[move["account_from_id"]],
            income_account_id=external_ids[move["account_to_id"]],
            expense_minor=move["amount_minor"],
            income_minor=move["amount_minor"],
            raw={"id": f"reconcile-transfer-{index}"},
        )
        for index, move in enumerate(plan["transfer_summary"]["transfers"])
    ]
    assert len(transfers) >= 2
    duplicate = replace(
        transfers[0], external_id="reconcile-duplicate", raw={"id": "reconcile-duplicate"}
    )
    gateway.items = [incoming, transfers[0], duplicate]
    await driver.message(OWNER, "/sync")
    async with database.transaction() as repo:
        await repo.update(envelopes, envelopes.c.slug == "groceries", monthly_plan_minor=2_212_300)
    await driver.callback(OWNER, message, apply)
    rendered, keyboard = transport.messages[OWNER, message]
    assert "Несколько похожих переводов" in rendered
    actions = {button.label: button.callback for button in buttons(keyboard)}
    assert "Пересчитать" in actions
    assert "✓ Я всё перевёл, применить план" in actions
    assert "✓ Применить исходный план" not in actions
    assert not await records(database, audit_log, action="apply_plan")

    gateway.items = [incoming, transfers[0]]
    await driver.message(OWNER, "/sync")
    await driver.callback(OWNER, message, actions["Проверить переводы"])
    rendered, keyboard = transport.messages[OWNER, message]
    assert f"Найдено переводов: 1 из {len(transfers)}" in rendered
    assert {button.label for button in buttons(keyboard)} == {
        "✓ Я всё перевёл, применить план",
        "Пересчитать",
        "Проверить переводы",
        "Детали по конвертам",
    }

    gateway.items = [incoming, *transfers]
    if auto_reconcile:

        async def fresh_sync(day):
            await app.sync(day)
            return True

        monkeypatch.setattr(app.plans, "fresh_sync", AsyncMock(side_effect=fresh_sync))
        await driver.message(OWNER, "/plan")
        message, keyboard = card(transport, "ПОСТУПЛЕНИЕ · +800 000 ₽")
        reconcile = next(
            button.callback
            for button in buttons(keyboard)
            if button.label == "✓ Перевёл и применил"
        )
        gateway.items = [incoming, transfers[0]]
        await app.sync(app.today())
        gateway.items = [incoming, *transfers]
        app.plans.fresh_sync.reset_mock()
        app.plans.fresh_sync.side_effect = None
        app.plans.fresh_sync.return_value = False
        failed = await driver.callback(OWNER, message, reconcile)
        assert (
            "answer",
            failed,
            "Не удалось обновить Zenmoney. Повторите применение позже.",
        ) in transport.calls
        assert not await records(database, audit_log, action="apply_plan")
        app.plans.fresh_sync.side_effect = fresh_sync
    else:
        await driver.message(OWNER, "/sync")
        await driver.callback(OWNER, message, actions["Проверить переводы"])
        rendered, keyboard = transport.messages[OWNER, message]
        assert f"Найдено переводов: {len(transfers)} из {len(transfers)}" in rendered
        assert "Шлюз + Фонды · Тестовый банк → Накопления · Тестовый банк" in rendered.splitlines()
        history = await records(database, telegram_messages, telegram_message_id=message)
        html = history[-1]["raw_payload"]["request"]["text"]
        assert html.startswith("<b>Проверка переводов</b>") and "<pre>" not in html
        reconcile = next(
            button.callback
            for button in buttons(keyboard)
            if button.label == "✓ Применить исходный план"
        )
    refresh = AsyncMock(wraps=app.refresh_dashboard)
    monkeypatch.setattr(app, "refresh_dashboard", refresh)
    reconciled = await driver.callback(OWNER, message, reconcile)
    refresh.assert_awaited_once_with(OWNER)
    if auto_reconcile:
        assert app.plans.fresh_sync.await_count == 2
    await driver.callback(OWNER, message, reconcile)
    (applied,) = await records(database, audit_log, action="apply_plan")
    assert applied["after_state"]["reconciled_original_plan"] is True
    assert len(set(applied["after_state"]["bank_transfer_raw_ids"])) == len(transfers)
    assert len(await records(database, allocation_plans)) == 1
    assert ("answer", reconciled, "✓ План применён") in transport.calls
    assert all((OWNER, item) not in transport.messages for item in (message, details, change))


async def test_pinned_dashboard_displays_original_overdue_deadline(runtime):
    app, transport, _, driver = runtime
    app.clock = lambda: datetime(2026, 12, 10, 10, tzinfo=UTC)
    await driver.message(OWNER, "/start")
    rendered, _ = transport.messages[OWNER, transport.pinned[OWNER]]
    assert any(
        line.startswith("07.12 Здоров… · ") and line.endswith("просрочено")
        for line in rendered.replace("\u00a0", " ").splitlines()
    ), rendered
    view = await app.dashboard.read(app.today())
    assert any(bill.due == date(2026, 12, 7) and bill.status == "overdue" for bill in view.bills)


@pytest.mark.parametrize("deletion_allowed", [True, False])
async def test_month_preview_is_read_only_and_stale_confirmation_rejected(
    database, runtime, deletion_allowed, monkeypatch
):
    app, transport, _, driver = runtime
    app.clock = lambda: datetime(2027, 2, 1, 10, tzinfo=UTC)
    period = "2027-01"
    day = date(2027, 1, 31)

    async def post(entries):
        async with database.transaction() as repo:
            await repo.lock_sync()
            await ensure_states(repo, (period,))
            envelope_ids = {row["slug"]: row["id"] for row in await repo.rows(envelopes)}
            event = await audit(
                repo, actor="user", entity_type="budget_period", entity_id=period, action="test"
            )
            await write_postings(
                repo,
                (Posting(kind, amount, envelope_ids[slug]) for kind, amount, slug in entries),
                audit_id=event,
                day=day,
            )

    await post(
        (
            ("allocation", 10_000, "groceries"),
            ("expense", 13_000, "cafes"),
            ("allocation", 20_000, "pharmacy"),
            ("allocation", 5_000, "mobile_1"),
        )
    )
    await driver.message(OWNER, "/close_month 2027-02")
    card(transport, "Месяц ещё не завершён")
    await driver.message(OWNER, "/close_month")
    preview, keyboard = card(transport, "Закрыть месяц · 2027-01")
    preview_text = transport.messages[OWNER, preview][0]
    assert "Переводы в банке" in preview_text
    assert "В следующий месяц перейдёт перерасход 30 ₽" in preview_text
    assert "50 ₽" in preview_text
    assert len(await records(database, ledger_entries)) == 4
    async with database.transaction() as repo:
        assert await repo.get(budget_periods, year_month="2027-02") is None
    await post((("allocation", 3_000, "groceries"),))
    old_callback = buttons(keyboard)[0].callback
    await driver.callback(OWNER, preview, old_callback)
    assert not await records(database, audit_log, action="close_month")
    assert any(
        "Повторите /close_month" in call[-1] for call in transport.calls if call[0] == "answer"
    )
    await driver.message(OWNER, "/close_month")
    latest = max(message_id for chat_id, message_id in transport.messages if chat_id == OWNER)
    _, keyboard = transport.messages[OWNER, latest]
    confirm = buttons(keyboard)[0].callback
    if not deletion_allowed:
        monkeypatch.setattr(transport, "delete", AsyncMock(side_effect=MessageCannotDelete))
    closed = await driver.callback(OWNER, latest, confirm)
    await driver.callback(OWNER, latest, confirm)
    assert ("answer", closed, "✓ Месяц закрыт") in transport.calls
    if deletion_allowed:
        assert (OWNER, latest) not in transport.messages
    else:
        final, keyboard = transport.messages[OWNER, latest]
        assert "✓ Закрыт месяц 2027-01" in final
        assert not keyboard
    assert len(await records(database, audit_log, action="close_month")) == 1
    health = (await records(database, envelopes, slug="pharmacy"))[0]
    async with database.transaction() as repo:
        assert (await repo.get(budget_periods, year_month=period))["status"] == "closed"
        state = await repo.get(
            envelope_period_state, envelope_id=health["id"], year_month="2027-02"
        )
    assert state["rollover_in_minor"] == 20_000


async def test_sync_db_error_remains_unacked_and_propagates_to_polling(runtime):
    app, transport, _, driver = runtime

    async def unavailable(_: date) -> None:
        raise SQLAlchemyError("store unavailable")

    app.sync = unavailable
    with pytest.raises(SQLAlchemyError):
        await driver.message(OWNER, "/sync")
    assert transport.calls == []


async def test_review_queue_hides_ignored_archived_and_own_transfers(database, runtime):
    app, transport, _, driver = runtime
    async with database.transaction() as repo:
        daily = (await repo.get(accounts, zenmoney_account_id=DAILY))["id"]
        gateway = (await repo.get(accounts, zenmoney_account_id=SHARED))["id"]
        archival = await repo.insert(
            accounts, zenmoney_account_id="archive", title="Закрыт", is_archived=True
        )
        ignored = await repo.insert(accounts, zenmoney_account_id="ignored", title="Пропуск")
        await repo.insert(account_role_bindings, account_id=archival["id"], role="daily_card")
        await repo.insert(account_role_bindings, account_id=ignored["id"], role="ignored")
        ids = {}
        for key, origin, destination, live in (
            ("tracked-history", daily, None, False),
            ("ignored-history", ignored["id"], None, True),
            ("archived-history", archival["id"], None, True),
            ("internal-history", daily, gateway, True),
            ("external-transfer", ignored["id"], daily, True),
        ):
            row = await repo.insert(
                raw_transactions,
                zenmoney_tx_id=key,
                tx_date=app.today(),
                tx_type="transfer" if destination else "expense",
                account_from_id=origin,
                account_to_id=destination,
                outcome_minor=1000,
                income_minor=1000 if destination else 0,
                ingested_live=live,
                payee=key,
                raw_json={"id": key},
            )
            ids[key] = row["id"]
    view = await app.dashboard.read(app.today())
    assert view.review_count == 1
    assert await app.reviews.pending(OWNER) == [ids["external-transfer"]]
    assert await app.reviews.pending_subject(OWNER, None) == (ids["external-transfer"], None)
    assert await app.reviews.pending_subject(OWNER, ids["tracked-history"]) == (
        ids["tracked-history"],
        None,
    )
    assert await app.reviews.pending_subject(OWNER, ids["archived-history"]) is None
    assert await app.reviews.pending_subject(OWNER, ids["ignored-history"]) is None
    assert await app.reviews.pending_subject(OWNER, ids["internal-history"]) is None
    assert await app.reviews.newest() == ids["external-transfer"]
    await driver.message(OWNER, f"/review {ids['internal-history']}")
    card(transport, "Операция недоступна для разбора")
    await driver.message(OWNER, f"/review #{ids['tracked-history']}")
    await driver.message(OWNER, "/review")
    reviews = await records(database, telegram_messages, message_type="review_card")
    assert [item["related_raw_tx_id"] for item in reviews] == [
        ids["tracked-history"],
        ids["external-transfer"],
    ]
    assert len(await records(database, raw_transactions)) == len(ids)


async def test_active_split_regular_chat_remainder_and_correction(database, runtime, monkeypatch):
    app, transport, gateway, driver = runtime
    gateway.items = [
        transaction("split-food", app.today(), 111500, payee="Покупка"),
        transaction("z-other-food", app.today(), 54238, payee="Другая"),
    ]

    async def no_model(*args, **kwargs):
        pytest.fail("Ожидался локальный расчёт")

    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    monkeypatch.setattr(app.assistant.llm, "complete", no_model)
    msg, keyboard = card(transport, "Списание · 1 115 ₽")
    await driver.callback(
        OWNER, msg, next(b.callback for b in buttons(keyboard) if b.label == "Разделить сумму")
    )

    def body():
        return transport.messages[OWNER, msg][0]

    def save():
        return next(
            b.callback
            for b in buttons(transport.messages[OWNER, msg][1])
            if b.label.startswith("✓ Записать")
        )

    assert "1 115 ₽" in body() and "Покупка" in body()
    await driver.message(OWNER, "Давай разделим ее между бытом кафе и продуктами")
    assert "Для дома" in body() and "Продукты" in body()
    await driver.message(OWNER, "Кафе 559\nБыт 271\nПродукты - все остальное")
    assert "Продукты · 285 ₽" in body()
    stale = save()
    await app.refresh_dashboards(review_queue=True)
    await driver.message(OWNER, "Кафе 339")
    assert "Продукты · 505 ₽" in body() and "Для дома · 271 ₽" in body()
    await driver.callback(OWNER, msg, stale)
    raw = (await records(database, raw_transactions, zenmoney_tx_id="split-food"))[0]
    assert raw["review_status"] == "pending_review"
    await driver.message(OWNER, "Кафе 339, быт 271, остальное продукты")
    await driver.callback(OWNER, msg, save())
    slugs = {e["id"]: e["slug"] for e in await records(database, envelopes)}
    entries = await records(database, ledger_entries, raw_tx_id=raw["id"], entry_type="expense")
    assert {slugs[e["envelope_id"]]: e["amount_minor"] for e in entries} == {
        "cafes": 33900,
        "household": 27100,
        "groceries": 50500,
    }
    assert (await records(database, raw_transactions, zenmoney_tx_id="z-other-food"))[0][
        "review_status"
    ] == "pending_review"
    assert "542,38 ₽" in body()
    assert not [
        m
        for m in await records(database, telegram_messages, message_type="ai_reply")
        if m["direction"] == "outbound"
    ]


def test_local_split_calculator():
    from app.interfaces.telegram.reviews import split_draft

    items = {
        1: {"slug": "cafes", "name": "Кафе и рестораны"},
        2: {"slug": "household", "name": "Для дома"},
        3: {"slug": "groceries", "name": "Продукты"},
    }

    def parse(text, prior=()):
        return split_draft(text, items, prior, 111538)

    parts = parse("Кафе 339,50; быт 271 ₽; продукты — всё остальное")
    assert [r["minor"] for r in parts] == [33950, 27100, 50488]
    assert parse("кафе 340.25", parts)[2]["minor"] == 50413
    assert parse("Кафе 1 000, остаток на продукты")[1]["minor"] == 11538
    for bad in [
        "кафе 339, кафе 271",
        "Кафе 2000, продукты остаток",
        "быт остаток, продукты остальное",
        "Кафе -339, Быт 271",
        "Быт 1,124",
        "Кафе 100; нет такой 10",
    ]:
        with pytest.raises(ValueError):
            parse(bad)
