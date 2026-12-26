import asyncio
import json
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from sqlalchemy.exc import DBAPIError
from structlog.testing import capture_logs

from app.application.ai_service import (
    NO_RESULT_REPLY,
    UNAVAILABLE_REPLY,
    AiService,
    ReadOnlyDatabase,
)
from app.application.ai_tools import SearchInput, _search_transactions
from app.application.budget_service import BudgetReadService
from app.application.classification_service import predict_operation
from app.application.llm_ports import AiUnavailable, Completion, ToolCall
from app.application.review_service import AlreadyClassifiedError, ReviewService
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    ai_interactions,
    audit_log,
    classification_events,
    envelope_period_state,
    envelopes,
    income_sources,
    ledger_entries,
    merchant_rules,
    one_off_goals,
    raw_transaction_revisions,
    raw_transactions,
    telegram_messages,
)
from app.infrastructure.llm.fake import FakeLLM, FakeSTT

pytestmark = pytest.mark.integration
DAY = date(2026, 12, 2)


def call(tool_name, **args):
    return ToolCall(f"call_{tool_name}", tool_name, json.dumps(args))


@pytest.fixture
async def ai_data(database):
    async with database.transaction() as repo:
        settings = {}
        for role, balance in (("daily_card", 40_000), ("gateway", 800_000), ("savings", 200_000)):
            account = await repo.insert(
                accounts, zenmoney_account_id=role, title=role, current_balance_minor=balance
            )
            await repo.insert(
                account_role_bindings, account_id=account["id"], role=role, is_primary=True
            )
            settings[role] = account["id"]
        for slug, name in (("groceries", "Продукты"), ("cafe", "Кафе")):
            category = await repo.insert(
                envelopes,
                slug=slug,
                name=name,
                layer="daily",
                account_role="daily_card",
                monthly_plan_minor=100_000,
                priority=1,
                control_mode="strict_weekly",
            )
            settings[slug] = category["id"]
        await repo.insert(
            income_sources,
            slug="lease",
            name="Аренда",
            expected_day=18,
            expected_amount_minor=530_000,
        )
        operation = await repo.insert(
            raw_transactions,
            zenmoney_tx_id="test-tx",
            account_from_id=settings["daily_card"],
            tx_date=DAY,
            tx_type="expense",
            outcome_minor=45_000,
            payee="Пекарня",
            payee_normalized="пекарня",
            raw_json={},
            ingested_live=True,
        )
        op = operation["id"]
        settings["tx"] = op
        await repo.insert(
            raw_transaction_revisions,
            raw_tx_id=op,
            revision_no=1,
            raw_json={},
            changed_fields={"payee": {"before": "Замена", "after": "Пекарня"}},
        )
        await predict_operation(repo, operation, None, key="initial-prediction")
        msg = await repo.insert(
            telegram_messages,
            direction="inbound",
            chat_id=333,
            text_content="что там с пекарней",
            telegram_message_id=98,
            message_type="text",
            related_raw_tx_id=op,
            raw_payload={},
        )
        settings["message"] = msg["id"]
        for chat_id in (333, 444):
            await repo.insert(
                telegram_messages,
                direction="edited",
                chat_id=chat_id,
                text_content=f"Пекарня в чате {chat_id}",
                telegram_message_id=97,
                message_type="review_card",
                related_raw_tx_id=op,
                raw_payload={},
            )
        return settings


def make_ai(database, fake, **kwargs):
    return AiService(
        database,
        fake,
        BudgetReadService(ReadOnlyDatabase(database), today=lambda: DAY),
        **kwargs,
    )


async def test_budget_and_transaction_search_share_the_configured_timezone(database, monkeypatch):
    monkeypatch.setenv("ZENMONEY_TIMEZONE", "Asia/Tokyo")
    monkeypatch.setattr(
        "app.application.budget_service.today_in",
        lambda timezone: date(2026, 12, 3) if timezone == "Asia/Tokyo" else DAY,
    )
    assert BudgetReadService(database).today() == date(2026, 12, 3)
    async with database.transaction() as repo:
        await repo.insert(
            telegram_messages,
            direction="inbound",
            chat_id=333,
            message_type="text",
            text_content="начало дня",
            raw_payload={},
            created_at=datetime(2026, 12, 1, 16, tzinfo=UTC),
        )
        options = SearchInput(query="начало", date_from=DAY, date_to=DAY)
        assert len((await _search_transactions(repo, options, 333))["messages"]) == 1
        monkeypatch.setenv("ZENMONEY_TIMEZONE", "Europe/Moscow")
        assert not (await _search_transactions(repo, options, 333))["messages"]


async def test_search_matches_goal_name_and_slug_using_active_postings(database, ai_data):
    async with database.transaction() as repo:
        goal = await repo.insert(
            one_off_goals,
            slug="sample_gifts",
            name="Подарки друзьям",
            target_month="2026-12",
            target_amount_minor=2_000_000,
        )
    operation = ai_data["tx"]
    review = ReviewService(database)
    await review.confirm(
        operation,
        {ai_data["cafe"]: 15_000},
        goal_parts={goal["id"]: 30_000},
        idempotency_key="gift-split",
    )

    async with database.transaction() as repo:
        for query in ("подарки друзьям", "sample_gifts"):
            options = SearchInput(query=query, envelope_slug="cafe")
            (row,) = (await _search_transactions(repo, options, None))["transactions"]
            assert row["id"] == operation
            assert row["envelope_amounts_minor"] == {"cafe": 15_000}
            assert row["goal_amounts_minor"] == {"sample_gifts": 30_000}

    await review.confirm(operation, {ai_data["cafe"]: 45_000}, idempotency_key="gift-reassign")

    async with database.transaction() as repo:
        old_goal = SearchInput(query="Подарки друзьям")
        assert not (await _search_transactions(repo, old_goal, None))["transactions"]
        by_id = SearchInput(query=str(operation))
        (row,) = (await _search_transactions(repo, by_id, None))["transactions"]
        assert row["envelope_amounts_minor"] == {"cafe": 45_000}
        assert row["goal_amounts_minor"] == {}


async def test_real_postgres_tools_dry_run_search_and_explicit_idempotent_drafts(database, ai_data):
    op = ai_data["tx"]
    session = uuid4()
    fake = FakeLLM(
        [
            Completion(
                calls=(
                    call("get_budget_snapshot", year_month="2026-12"),
                    call("get_cashflow_timeline", days=45),
                    call(
                        "search_transactions",
                        query="Пекарня",
                        date_from="2026-12-01",
                        date_to="2026-12-31",
                        envelope_slug=None,
                    ),
                    call(
                        "simulate_expense",
                        amount_minor=54_000,
                        date="2026-12-06",
                        target_envelope_slug="groceries",
                    ),
                    call(
                        "simulate_income_change",
                        income_slug="lease",
                        new_amount_minor=0,
                        delay_days=4,
                    ),
                    call(
                        "propose_one_off_goal",
                        name="Купить подарок",
                        amount_minor=6000,
                        target_month="2026-12",
                    ),
                    call(
                        "propose_tx_classification",
                        raw_tx_id=op,
                        envelope_slug=None,
                        split_items=[
                            {"envelope_slug": "groceries", "amount_minor": 40_000},
                            {"envelope_slug": "cafe", "amount_minor": 5_000},
                        ],
                    ),
                ),
                tokens_in=100,
                tokens_out=50,
            ),
            Completion("Прогноз готов 🚀", tokens_in=120, tokens_out=30),
        ]
    )
    ai = make_ai(database, fake, secrets=("provider-key-only-for-test",))
    async with database.transaction() as repo:
        before = await repo.rows(envelope_period_state)
    answer = await ai.answer(
        "Бюджет provider-key-only-for-test",
        session_id=session,
        telegram_message_id=ai_data["message"],
        reply_raw_tx_id=op,
    )
    assert answer.text == "Прогноз готов"
    assert [draft.kind for draft in answer.drafts] == ["goal", "classification"]
    async with database.transaction() as repo:
        interaction = await repo.get(ai_interactions, id=answer.interaction_id)
        assert interaction["session_id"] == session
        assert interaction["telegram_message_id"] == ai_data["message"]
        assert interaction["model_name"] == "fake-local"
        assert "эмодзи" in interaction["system_prompt"]
        assert "provider-key-only-for-test" not in interaction["user_prompt"]
        assert (interaction["tokens_in"], interaction["tokens_out"]) == (220, 80)
        assert interaction["latency_ms"] >= 0
        assert "Прогноз готов" in interaction["assistant_reply"]
        responses = {item["name"]: item["data"] for item in interaction["tool_results"]}
        assert len(interaction["tool_calls"]) == len(responses) == 7
        assert not [item for item in responses.values() if "error" in item]
        assert responses["get_budget_snapshot"]["savings_balance_minor"] == 200_000
        assert responses["get_cashflow_timeline"]["windows"]
        assert responses["simulate_expense"]["envelope_available_after_minor"] == -54_000
        assert responses["simulate_income_change"]["assumed_date"] == "2026-12-22"
        search = responses["search_transactions"]
        assert search["transactions"][0]["id"] == op
        assert search["revisions"][0]["changed_fields"]["payee"]["before"] == "Замена"
        assert search["edits"][0]["action"] == "classify_operation"
        assert "Пекарня в чате 333" in {msg["text_content"] for msg in search["messages"]}
        assert "Пекарня в чате 444" not in {msg["text_content"] for msg in search["messages"]}
        assert not await repo.rows(one_off_goals)
        assert not await repo.rows(ledger_entries)
        assert await repo.rows(envelope_period_state) == before

    with pytest.raises(DBAPIError, match="read-only"):
        async with ai.read_db.transaction() as repo:
            await repo.insert(
                one_off_goals,
                slug="forbidden",
                name="Forbidden",
                target_month="2026-12",
                target_amount_minor=5,
            )

    goal, classification = answer.drafts
    with pytest.raises(ValueError, match="не найдено"):
        await ai.confirm_draft(goal.interaction_id, goal.index, session_id=uuid4())
    applied = await asyncio.gather(
        *(ai.confirm_draft(goal.interaction_id, goal.index, session_id=session) for _ in range(2))
    )
    assert sorted(applied) == [False, True]
    assert await ai.confirm_draft(
        classification.interaction_id, classification.index, session_id=session
    )
    assert not await ai.confirm_draft(
        classification.interaction_id, classification.index, session_id=session
    )
    async with database.transaction() as repo:
        assert [row["target_amount_minor"] for row in await repo.rows(one_off_goals)] == [6000]
        assert sorted(row["amount_minor"] for row in await repo.rows(ledger_entries)) == [
            5000,
            40_000,
        ]
        assert (await repo.get(raw_transactions, id=op))["review_status"] == "split"
        assert (
            await repo.get(
                audit_log, idempotency_key=f"ai-draft:{goal.interaction_id}:{goal.index}"
            )
        )["actor"] == "user"


async def test_voice_reply_and_stale_classification_confirmation(database, ai_data):
    session = uuid4()
    ai = make_ai(database, FakeLLM(), stt=FakeSTT())
    transcript = await ai.transcribe(
        b"local test audio", "voice.ogg", session_id=session, telegram_message_id=ai_data["message"]
    )
    assert transcript == "Продукты"
    response = await ai.answer(
        transcript,
        session_id=session,
        telegram_message_id=ai_data["message"],
        reply_raw_tx_id=ai_data["tx"],
    )
    assert len(response.drafts) == 1
    expense = response.drafts[0]
    assert expense.data["parts"][0]["envelope_id"] == ai_data["groceries"]
    async with database.transaction() as repo:
        rows = await repo.rows(
            ai_interactions,
            ai_interactions.c.session_id == session,
            order_by=(ai_interactions.c.id,),
        )
        assert [row["model_name"] for row in rows] == ["fake-stt-local", "fake-local"]
        assert rows[0]["assistant_reply"] == "Продукты"
        await repo.update(
            raw_transactions, raw_transactions.c.id == ai_data["tx"], outcome_minor=46_000
        )
    with pytest.raises(ValueError, match="Операция изменилась"):
        await ai.confirm_draft(expense.interaction_id, expense.index, session_id=session)
    async with database.transaction() as repo:
        assert not await repo.rows(ledger_entries)


async def test_shared_review_keeps_first_decision_against_concurrent_human_and_ai(
    database, ai_data
):
    ai = make_ai(database, FakeLLM())
    session = uuid4()
    answer = await ai.answer(
        "Продукты",
        session_id=session,
        telegram_message_id=ai_data["message"],
        reply_raw_tx_id=ai_data["tx"],
    )
    (draft,) = answer.drafts
    review = ReviewService(database)
    outcomes = await asyncio.gather(
        review.confirm(
            ai_data["tx"],
            {ai_data["cafe"]: 45_000},
            idempotency_key="shared-review-first",
            require_pending=True,
            actor_name="Иван",
            actor_user_id=111,
        ),
        ai.confirm_draft(
            draft.interaction_id,
            draft.index,
            session_id=session,
            require_pending=True,
            actor_name="Анна",
            actor_user_id=222,
        ),
        return_exceptions=True,
    )
    assert outcomes.count(True) == 1
    loser = next(result for result in outcomes if result is not True)
    assert isinstance(loser, AlreadyClassifiedError)
    winner_name, winner_user, category = (
        ("Иван", 111, "Кафе") if outcomes[0] is True else ("Анна", 222, "Продукты")
    )
    assert (loser.actor_name, loser.actor_user_id, loser.category) == (
        winner_name,
        winner_user,
        category,
    )
    assert str(loser) == f"Уже разобрал(а) {winner_name} → {category}"
    async with database.transaction() as repo:
        decisions = await repo.rows(audit_log, audit_log.c.action == "expense")
        assert [decision["after_state"]["actor_user_id"] for decision in decisions] == [winner_user]
        entries = await repo.rows(ledger_entries)
        assert [entry["amount_minor"] for entry in entries] == [45_000]


async def test_shared_income_keeps_source_and_attribution(database, ai_data):
    async with database.transaction() as repo:
        row = await repo.insert(
            raw_transactions,
            zenmoney_tx_id="shared-income",
            tx_type="income",
            tx_date=DAY,
            income_minor=90_000,
            account_to_id=ai_data["gateway"],
            raw_json={},
        )
        source = await repo.get(income_sources, slug="lease")
    review = ReviewService(database)
    assert await review.confirm_income(
        row["id"],
        idempotency_key="lease-receipt",
        income_source_id=source["id"],
        require_pending=True,
        actor_name="Анна",
        actor_user_id=222,
    )
    with pytest.raises(AlreadyClassifiedError, match="Анна → Аренда"):
        await review.confirm_income(
            row["id"],
            idempotency_key="lease-receipt",
            require_pending=True,
            actor_name="Иван",
            actor_user_id=111,
        )
    async with database.transaction() as repo:
        row = await repo.get(raw_transactions, id=row["id"])
        assert row["income_source_id"] == source["id"]
        decision = await repo.get(audit_log, idempotency_key="lease-receipt")
        assert decision["after_state"]["actor_user_id"] == 222


async def test_shared_reimbursement_resolves_review_in_same_transaction(database, ai_data):
    async with database.transaction() as repo:
        await repo.insert(
            account_role_bindings,
            account_id=ai_data["gateway"],
            role="sinking_funds",
            is_primary=True,
        )
        gift = await repo.insert(
            one_off_goals,
            slug="gift",
            name="Подарок",
            target_month="2026-12",
            target_amount_minor=45_000,
        )
        transfer = await repo.insert(
            raw_transactions,
            zenmoney_tx_id="shared-reimbursement",
            tx_type="transfer",
            tx_date=DAY,
            income_minor=25_000,
            outcome_minor=25_000,
            account_from_id=ai_data["gateway"],
            account_to_id=ai_data["daily_card"],
            raw_json={},
        )
    review = ReviewService(database)
    await review.confirm(
        ai_data["tx"],
        {},
        goal_parts={gift["id"]: 45_000},
        idempotency_key="expense-on-card",
    )
    assert (
        await review.confirm_reimbursement(
            transfer["id"],
            idempotency_key="settled-by-second",
            require_pending=True,
            actor_name="Анна",
            actor_user_id=222,
        )
        == 25_000
    )
    with pytest.raises(AlreadyClassifiedError, match="Анна → возмещение"):
        await review.confirm_reimbursement(
            transfer["id"],
            idempotency_key="settled-by-first",
            require_pending=True,
            actor_name="Иван",
            actor_user_id=111,
        )
    async with database.transaction() as repo:
        assert (await repo.get(raw_transactions, id=transfer["id"]))["review_status"] == "ignored"
        assert [
            entry["amount_minor"]
            for entry in await repo.rows(
                ledger_entries, ledger_entries.c.entry_type == "reimbursement_settled"
            )
        ] == [-25_000]


async def test_live_classifier_idempotency_and_llm_failure_logging(database, ai_data):
    session = uuid4()
    ai = make_ai(
        database,
        FakeLLM(
            [
                AiUnavailable("private upstream error"),
                Completion(
                    json.dumps(
                        {
                            "suggested_envelope_slug": "groceries",
                            "top_3_alternatives": ["cafe"],
                            "confidence": 88,
                            "reason": "Продовольственная покупка",
                        }
                    )
                ),
            ]
        ),
    )
    reply = await ai.answer("Сколько осталось?", session_id=session)
    assert reply.text == UNAVAILABLE_REPLY
    assert await ai.suggest_pending_batch(limit=1) == 1
    assert await ai.suggest_pending_batch(limit=1) == 0
    async with database.transaction() as repo:
        rows = await repo.rows(classification_events, order_by=(classification_events.c.id,))
        assert [row["prediction_source"] for row in rows] == ["none", "llm"]
        assert rows[-1]["predicted_envelope_id"] == ai_data["groceries"]
        picks = await repo.rows(audit_log, audit_log.c.actor == "ai_proposal")
        assert picks[0]["after_state"]["alternatives"] == [ai_data["cafe"]]
        attempts = await repo.rows(ai_interactions, order_by=(ai_interactions.c.id,))
        assert len(attempts) == 2
        assert "private upstream error" not in attempts[0]["assistant_reply"]
        assert (await repo.get(raw_transactions, id=ai_data["tx"]))[
            "review_status"
        ] == "pending_review"
        assert not await repo.rows(ledger_entries)


async def test_reply_classifies_incoming_transfer_by_credited_amount(database, ai_data):
    async with database.transaction() as repo:
        external = await repo.insert(accounts, zenmoney_account_id="external", title="External")
        credit = await repo.insert(
            raw_transactions,
            zenmoney_tx_id="external-incoming",
            tx_date=DAY,
            tx_type="transfer",
            account_from_id=external["id"],
            account_to_id=ai_data["daily_card"],
            outcome_minor=0,
            income_minor=7300,
            raw_json={},
        )
    session = uuid4()
    ai = make_ai(database, FakeLLM())
    response = await ai.answer("это Продукты", session_id=session, reply_raw_tx_id=credit["id"])
    (draft,) = response.drafts
    assert draft.data["action"] == "refund"
    assert draft.data["parts"][0]["amount_minor"] == 7300
    assert await ai.confirm_draft(draft.interaction_id, draft.index, session_id=session)
    async with database.transaction() as repo:
        (posting,) = await repo.rows(ledger_entries)
        assert (posting["entry_type"], posting["amount_minor"]) == ("refund", -7300)


async def test_unavailable_answer_logs_the_redacted_adapter_error(database):
    secret = "synthetic-secret-for-log-test"

    class BrokenLLM(FakeLLM):
        async def complete(self, *args, **kwargs):
            raise AiUnavailable(f"authentication rejected: {secret}")

    ai = AiService(database, BrokenLLM(), secrets=(secret,))
    with capture_logs() as logs:
        answer = await ai.answer("Покажи бюджет", session_id=uuid4(), today=DAY)
    assert answer.text == UNAVAILABLE_REPLY
    assert [entry for entry in logs if entry["event"] == "ai_answer_unavailable"] == [
        {
            "event": "ai_answer_unavailable",
            "error_type": "AiUnavailable",
            "reason": "authentication rejected: [скрыто]",
            "adapter": "BrokenLLM",
            "model": ai.llm.model_name,
            "log_level": "warning",
        }
    ]
    assert secret not in str(logs)


async def test_tool_failure_keeps_full_ai_interaction_and_contains_error(database, ai_data):
    session = uuid4()
    tool = call("get_budget_snapshot", year_month="2026-12")
    fake = FakeLLM(
        [Completion(calls=(tool,), tokens_in=87), Completion("Данные временно недоступны.")]
    )

    class FailingBudget:
        async def snapshot(self, month):
            raise RuntimeError("sensitive error details")

    ai = AiService(database, fake, FailingBudget())
    answer = await ai.answer(
        "Покажи бюджет", session_id=session, telegram_message_id=ai_data["message"]
    )
    assert answer.text == "Данные временно недоступны."
    assert not answer.drafts
    async with database.transaction() as repo:
        entry = await repo.get(ai_interactions, id=answer.interaction_id)
        assert entry["session_id"] == session
        assert entry["tokens_in"] == 87
        assert [item["id"] for item in entry["tool_calls"]] == [tool.id]
        assert entry["tool_results"] == [
            {
                "call_id": tool.id,
                "name": tool.name,
                "data": {"error": "Данные временно недоступны"},
                "draft_kind": None,
            }
        ]
        assert "sensitive error details" not in str(entry)
        assert not await repo.rows(ledger_entries)


async def test_ai_can_repeat_amount_in_clarifying_question_but_not_after_failed_tool(
    database, ai_data
):
    session = uuid4()
    question = "Как разделить 420 ₽ между продуктами и кафе?"
    fake = FakeLLM(
        [
            Completion(question),
            Completion(calls=(call("get_budget_snapshot", year_month="2026-20"),)),
            Completion("На продукты осталось 420 ₽."),
        ]
    )
    ai = AiService(database, fake)
    answer = await ai.answer(
        "Раздели 420 ₽ между продуктами и кафе",
        session_id=session,
        reply_raw_tx_id=ai_data["tx"],
        require_split=True,
    )
    assert answer.text == question
    answer = await ai.answer("Сколько осталось на продукты?", session_id=session)
    assert answer.text == NO_RESULT_REPLY


async def test_ai_split_requires_two_categories_even_when_model_picks_one(database, ai_data):
    ai = make_ai(
        database,
        FakeLLM(
            [
                Completion(
                    calls=(
                        call(
                            "propose_tx_classification",
                            raw_tx_id=ai_data["tx"],
                            envelope_slug="groceries",
                            split_items=None,
                        ),
                    ),
                ),
                Completion("Укажите категории и суммы."),
            ]
        ),
    )
    result = await ai.answer(
        "Раздели чек", session_id=uuid4(), reply_raw_tx_id=ai_data["tx"], require_split=True
    )
    assert not result.drafts
    async with database.transaction() as repo:
        entry = await repo.get(ai_interactions, id=result.interaction_id)
        assert entry["tool_results"][0]["data"] == {
            "error": "Для разбиения укажите минимум две категории"
        }
        assert not await repo.rows(ledger_entries)


async def test_corrections_retrain_a_learned_merchant_and_keep_scoped_rules(database, ai_data):
    review = ReviewService(database)
    wrong, chosen = ai_data["groceries"], ai_data["cafe"]

    async def add_tx(key, *, predict=True):
        async with database.transaction() as repo:
            row = await repo.insert(
                raw_transactions,
                zenmoney_tx_id=key,
                account_from_id=ai_data["daily_card"],
                tx_date=DAY,
                tx_type="expense",
                outcome_minor=45_000,
                merchant_id="merchant",
                payee="Пекарня",
                payee_normalized="пекарня",
                raw_json={},
                ingested_live=True,
            )
            if predict:
                await predict_operation(repo, row, None, key=f"predict:{key}")
            return row["id"]

    first = await add_tx("first-confirmation")
    assert await review.confirm(first, {wrong: 45_000}, idempotency_key="picked-first")
    second = await add_tx("first-correction")
    async with database.transaction() as repo:
        first_rule = await repo.get(merchant_rules, pattern="пекарня")
        before = await repo.get(classification_events, raw_tx_id=second)
        assert before["predicted_envelope_id"] == wrong
        await repo.update(
            merchant_rules, merchant_rules.c.id == first_rule["id"], auto_approve=True
        )
        scoped = await repo.insert(
            merchant_rules,
            action="classify",
            pattern="пекарня",
            match_type="exact",
            target_envelope_id=wrong,
            day_start=4,
            day_end=5,
        )
    assert await review.confirm(second, {chosen: 45_000}, idempotency_key="picked-second")
    assert await review.confirm(first, {chosen: 45_000}, idempotency_key="reassign-first")
    assert await review.confirm(first, {chosen: 45_000}, idempotency_key="repeat-same-choice")
    final = await add_tx("prediction-after-retraining")
    async with database.transaction() as repo:
        before = await repo.get(merchant_rules, id=first_rule["id"])
        after = await repo.get(merchant_rules, target_envelope_id=chosen, pattern="пекарня")
        untouched = await repo.get(merchant_rules, id=scoped["id"])
        prediction = await repo.get(classification_events, raw_tx_id=final)
        assert before["confirmed_count"] == 0 and before["override_count"] == 2
        assert not before["auto_approve"]
        assert after["confirmed_count"] == 2
        assert untouched["confirmed_count"] == untouched["override_count"] == 0
        assert prediction["predicted_envelope_id"] == chosen
