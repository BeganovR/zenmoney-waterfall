import asyncio
import hmac
import json
import time
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime
from urllib.parse import urlencode
from uuid import uuid4

import pytest
import test_ai_service
import test_miniapp_api
import test_telegram_e2e
from httpx import ASGITransport, AsyncClient
from test_ai_service import call, make_ai
from test_application_services import DAY, Gateway, configure, operation, tx_id
from test_miniapp_api import TODAY
from test_telegram_e2e import MARINA, OWNER, records, transaction
from test_telegram_shared_mode import chat_card

from app.application.ledger_store import as_posting, ensure_states, net_reimbursement
from app.application.llm_ports import Completion
from app.application.month_close_service import MonthCloseService
from app.application.ports import AccountSnapshot
from app.application.review_service import ReviewService
from app.application.waterfall_service import WaterfallService, read_cashflow_snapshot
from app.domain.ledger import project_entries
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    ai_interactions,
    allocation_plan_items,
    allocation_plans,
    audit_log,
    budget_periods,
    envelope_period_state,
    ledger_entries,
    one_off_goals,
    raw_transactions,
    telegram_messages,
)
from app.infrastructure.llm.fake import FakeLLM
from app.interfaces.api.auth import WebAppAuth
from app.interfaces.api.main import create_app

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime
configured = test_miniapp_api.configured
ai_data = test_ai_service.ai_data


async def test_every_http_route_and_concurrent_writes_on_postgres(database, configured):
    token, first, second = "1:synthetic-stress-test", 801, 802
    now = int(time.time())

    def auth(user, *, age=0, secret=token, key=None):
        fields = {"auth_date": str(now - age), "user": json.dumps({"id": user})}
        check = "\n".join(f"{name}={value}" for name, value in sorted(fields.items()))
        signature = hmac.digest(
            hmac.digest(b"WebAppData", secret.encode(), "sha256"), check.encode(), "sha256"
        )
        headers = {"X-Telegram-Init-Data": urlencode({**fields, "hash": signature.hex()})}
        return {**headers, "Idempotency-Key": key} if key else headers

    application = create_app(
        database,
        auth=WebAppAuth(bot_token=token, allowed_user_ids=frozenset({first, second})),
        today=lambda: TODAY,
    )
    data = configured
    async with database.transaction() as repo:
        card = await repo.insert(
            accounts,
            zenmoney_account_id="stress-api-credit-card",
            title="Кредитка",
            current_balance_minor=-30_050,
        )
        await repo.insert(account_role_bindings, account_id=card["id"], role="credit_card_pool")
        purchase = await repo.insert(
            raw_transactions,
            tx_date=TODAY,
            tx_type="expense",
            outcome_minor=10_000,
            account_from_id=data["daily"],
            zenmoney_tx_id="stress-api-purchase",
            raw_json={},
        )
        transfer = await repo.insert(
            raw_transactions,
            tx_date=TODAY,
            tx_type="transfer",
            outcome_minor=7_000,
            income_minor=7_000,
            account_from_id=data["gateway"],
            account_to_id=data["daily"],
            zenmoney_tx_id="stress-api-transfer",
            raw_json={},
        )
    await ReviewService(database).confirm(
        purchase["id"], {data["fund"]: 10_000}, idempotency_key="stress-api-purchase"
    )

    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:

        async def request(method, path, body=None, *, user=first, key=None, expected):
            response = await client.request(method, path, json=body, headers=auth(user, key=key))
            assert response.status_code == expected, (method, path, response.text)
            assert response.headers["cache-control"] == "no-store"
            return response.json() if response.content else None

        await request("GET", "/api/health", expected=200)
        for user in (first, second):
            await request("GET", "/api/plan", user=user, expected=200)
            timeline = await request("GET", "/api/timeline", user=user, expected=200)
            (payoff,) = [
                event
                for window in timeline["windows"]
                for event in window["events"]
                if event["id"] == "credit_card_payoff"
            ]
            assert payoff["amount_minor"] == -30_050 and not payoff["editable"]
        await request("POST", "/api/timeline/events/credit_card_payoff/mark-paid", expected=409)
        for headers, expected in (
            (auth(803), 403),
            (auth(first, age=4000), 401),
            (auth(first, secret="wrong"), 401),
        ):
            for path in ("/api/plan", "/api/timeline"):
                assert (await client.get(path, headers=headers)).status_code == expected
            forbidden = await client.post(
                "/api/goals",
                headers=headers,
                json={
                    "name": "Не сохранить",
                    "target_month": "2026-12",
                    "target_amount_minor": 500,
                },
            )
            assert forbidden.status_code == expected

        bill = f"/api/timeline/events/bill:{data['bill']}:2026-12"
        create_goal = {
            "name": "Тестовая цель",
            "target_month": "2026-12",
            "target_amount_minor": 2_000,
        }
        bindings = [
            {"account_id": data[account], "role": role, "is_primary": True}
            for account, role in (
                ("gateway", "gateway"),
                ("gateway", "sinking_funds"),
                ("daily", "daily_card"),
                ("savings", "savings"),
            )
        ]
        routes = [
            ("POST", f"{bill}/reschedule", {"date": "2026-12-05"}, {"date": "2026-12-06"}, 200),
            ("POST", f"{bill}/mark-paid", None, None, 200),
            (
                "POST",
                "/api/timeline/expenses",
                {"name": "Страховка", "amount_minor": 700, "date": "2026-12-11"},
                {"name": "Другая", "amount_minor": 701, "date": "2026-12-11"},
                201,
            ),
            ("PATCH", f"/api/envelopes/{data['bill']}", {"due_day": 5}, {"due_day": 6}, 204),
            ("POST", "/api/goals", create_goal, {**create_goal, "target_amount_minor": 5_000}, 201),
            (
                "PUT",
                "/api/accounts/bindings",
                {"bindings": bindings},
                {"bindings": list(reversed(bindings[:-1]))},
                204,
            ),
            (
                "PATCH",
                f"/api/rules/{data['editable_rule']}",
                {"auto_approve": True},
                {"auto_approve": False},
                204,
            ),
            ("DELETE", f"/api/rules/{data['editable_rule']}", None, None, 204),
            (
                "POST",
                "/api/reimbursement/settle",
                {"raw_tx_id": transfer["id"]},
                {"raw_tx_id": transfer["id"], "amount_minor": 1},
                200,
            ),
        ]
        for offset, (method, path, body, different, status) in enumerate(routes):
            key = f"stress-route-{offset}"
            responses = await asyncio.wait_for(
                asyncio.gather(
                    request(method, path, body, key=key, expected=status),
                    request(method, path, body, user=second, key=key, expected=status),
                ),
                timeout=12,
            )
            assert responses[0] == responses[1]
            if different is not None:
                await request(method, path, different, key=key, expected=409)
            if path == "/api/goals":
                goal_id = responses[0]["id"]
            if path.endswith("/settle"):
                assert responses[0] == {"settled_minor": 7_000}

        goal = f"/api/goals/{goal_id}"
        await request("PATCH", goal, {"name": "Уточнённая цель"}, key="stress-rename", expected=204)
        await request("PATCH", goal, {"name": "Другая"}, key="stress-rename", expected=409)
        await request("PATCH", goal, {"status": "completed"}, expected=204)
        await request("PATCH", goal, {"name": "Уточнённая цель"}, key="stress-rename", expected=204)
        await request("PATCH", goal, {"name": "Закрытая"}, expected=409)
        cancel_id = (await request("POST", "/api/goals", create_goal, expected=201))["id"]
        for user in (first, second):
            await request(
                "DELETE", f"/api/goals/{cancel_id}", user=user, key="stress-cancel", expected=204
            )
        await request("DELETE", goal, key="stress-cancel", expected=409)
        await request("POST", f"{bill}/reschedule", {"date": "2026-12-08"}, expected=409)
        await request("PATCH", f"/api/rules/{data['rule']}", {"auto_approve": True}, expected=409)
        invalid_calls = [
            ("GET", "/api/timeline?days=91", None, 422),
            ("POST", f"{bill}/reschedule", {"date": "2026-02-30"}, 422),
            ("POST", "/api/timeline/events/bill:99999:2026-12/mark-paid", None, 404),
            (
                "POST",
                "/api/timeline/expenses",
                {"name": "Тест", "amount_minor": -1, "date": "2026-12-11"},
                422,
            ),
            ("PATCH", f"/api/envelopes/{data['bill']}", {"monthly_plan_minor": "100"}, 422),
            ("PATCH", "/api/envelopes/99999", {"monthly_plan_minor": 100}, 404),
            ("POST", "/api/goals", {**create_goal, "target_month": "2026-13"}, 422),
            ("PATCH", "/api/goals/99999", {"name": "Тест"}, 404),
            ("DELETE", "/api/goals/99999", None, 404),
            (
                "PUT",
                "/api/accounts/bindings",
                {"bindings": [{**bindings[0], "role": "unknown"}]},
                422,
            ),
            (
                "PUT",
                "/api/accounts/bindings",
                {"bindings": [{**bindings[0], "account_id": 99999}]},
                404,
            ),
            ("PATCH", "/api/rules/99999", {"auto_approve": True}, 404),
            ("DELETE", "/api/rules/99999", None, 404),
            ("POST", "/api/reimbursement/settle", {"raw_tx_id": 99999}, 404),
            (
                "POST",
                "/api/reimbursement/settle",
                {"raw_tx_id": transfer["id"], "amount_minor": 0},
                422,
            ),
        ]
        for method, path, body, status in invalid_calls:
            await request(method, path, body, expected=status)

        await asyncio.wait_for(
            asyncio.gather(
                *(
                    request(
                        "PATCH",
                        f"/api/envelopes/{data['bill']}",
                        {"monthly_plan_minor": 15_000 + i},
                        user=(first, second)[i % 2],
                        expected=204,
                    )
                    for i in range(10)
                ),
                *(
                    request(
                        "POST",
                        "/api/goals",
                        {**create_goal, "name": f"Параллельно {i}"},
                        key=f"stress-concurrent-goal-{i}",
                        user=(second, first)[i % 2],
                        expected=201,
                    )
                    for i in range(10)
                ),
            ),
            timeout=18,
        )
        plan = await request("GET", "/api/plan", expected=200)
        assert plan["pending_reimbursement_minor"] == 3_000
        latest = next(row for row in plan["envelopes"] if row["id"] == data["bill"])
        assert latest["monthly_plan_minor"] in range(15_000, 15_010)

    async with database.transaction() as repo:
        assert len(await repo.rows(one_off_goals)) == 12
        postings = await repo.rows(
            ledger_entries, ledger_entries.c.entry_type == "reimbursement_settled"
        )
        assert [row["amount_minor"] for row in postings] == [-7_000]


async def test_multi_month_finance_and_provider_stress_on_postgres(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.accounts.append(
        AccountSnapshot("credit", "Кредитка", None, "ccard", "RUB", -30_050, False, True, {})
    )
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=1_650_050)
    await sync.sync(DAY)
    async with database.transaction() as repo:
        credit = await repo.get(accounts, zenmoney_account_id="credit")
        await repo.insert(account_role_bindings, account_id=credit["id"], role="credit_card_pool")
        goal = await repo.insert(
            one_off_goals,
            slug="stress-gift",
            name="Подарок",
            target_month="2026-12",
            target_amount_minor=70_000,
        )

    receipts = [operation("income-dec", 1_000_000, expense=None, income="gateway")]
    purchases = [
        operation(
            f"buy-{i}", 2_000 + i, expense="credit" if i % 6 == 0 else "daily", hold=i % 7 == 0
        )
        for i in range(60)
    ]
    refunds = [operation(f"return-{i}", 50, expense=None, income="daily") for i in range(5)]
    gateway.transactions = receipts + purchases + refunds
    assert (await sync.sync(DAY)).inserted == 66
    waterfall = WaterfallService(database)
    review = ReviewService(database)
    income_id = await tx_id(database, "income-dec")
    await review.confirm_income(income_id, idempotency_key="stress-confirm-income-dec")
    purchase_ids = [await tx_id(database, f"buy-{i}") for i in range(60)]

    async def classify(index):
        amount = 2_000 + index
        if index % 6 == 0:
            parts, goals = {ids["groceries"]: amount}, None
        elif index % 6 == 1:
            parts, goals = {}, {goal["id"]: amount}
        elif index % 6 == 2:
            parts, goals = {ids["fund"]: amount}, None
        else:
            left = amount // 3
            parts, goals = {ids["groceries"]: left, ids["cafes"]: amount - left}, None
        return await review.confirm(
            purchase_ids[index], parts, goal_parts=goals, idempotency_key=f"stress-buy-{index}"
        )

    for start in range(0, 60, 10):
        assert all(
            await asyncio.wait_for(
                asyncio.gather(*(classify(i) for i in range(start, start + 10))), timeout=20
            )
        )
    for i in range(5):
        await review.confirm(
            await tx_id(database, f"return-{i}"),
            {ids["fund"]: 50},
            action="refund",
            idempotency_key=f"stress-refund-{i}",
        )
    assert not await classify(0)
    for i in (7, 14, 21):
        purchases[i] = operation(f"buy-{i}", 3_000 + i, day=DAY.replace(day=3))
    purchases[9] = operation("buy-9", 2_009, deleted=True)
    gateway.transactions = receipts + purchases + refunds
    assert (await sync.sync(DAY.replace(day=3))).revised == 4
    assert (await sync.sync(DAY.replace(day=3))).revised == 0
    current = DAY
    plan_id = await waterfall.propose([income_id], as_of=current, idempotency_key="stress-plan-dec")
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=plan_id)
        moves = plan["transfer_summary"]["transfers"]
        assert any(move["account_to_id"] == credit["id"] for move in moves)
        assert sum(move["reimbursement_minor"] for move in moves) > 0
    assert await waterfall.apply(plan_id, idempotency_key="stress-apply-dec")
    async with database.transaction() as repo:
        by_id = {row["id"]: row["zenmoney_account_id"] for row in await repo.rows(accounts)}
    december_transfers = [
        operation(
            f"stress-bank-dec-{number}",
            move["amount_minor"],
            day=current,
            expense=by_id[move["account_from_id"]],
            income=by_id[move["account_to_id"]],
        )
        for number, move in enumerate(moves)
    ]
    receipts[0] = operation("income-dec", 1_001_000, expense=None, income="gateway")
    gateway.transactions = receipts + purchases + refunds + december_transfers
    await sync.sync(current)

    january = date(2027, 1, 2)
    month_close = MonthCloseService(database)
    await month_close.close("2026-12", as_of=january, idempotency_key="stress-close-dec")
    gateway.transactions[1] = operation("buy-0", 2_600, expense="credit")
    await sync.sync(current)
    january_receipt = operation("income-jan", 1_200_000, expense=None, income="daily", day=january)
    gateway.transactions += [january_receipt, operation("january-fund", 14_000, day=january)]
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=1_850_050)
    gateway.accounts[-1] = replace(gateway.accounts[-1], balance_minor=0)
    await sync.sync(january)
    income_jan = await tx_id(database, "income-jan")
    await review.confirm_income(income_jan, idempotency_key="stress-confirm-jan")
    await review.confirm(
        await tx_id(database, "january-fund"),
        {ids["fund"]: 14_000},
        idempotency_key="stress-fund-jan",
    )
    january_plan = await waterfall.propose(
        [income_jan], as_of=january, idempotency_key="stress-plan-jan"
    )
    async with database.transaction() as repo:
        record = await repo.get(allocation_plans, id=january_plan)
        by_id = {row["id"]: row["zenmoney_account_id"] for row in await repo.rows(accounts)}
        january_cash = record["transfer_summary"]
        assert january_cash["reimbursement_without_transfer_minor"] or any(
            move["reimbursement_netted"] for move in january_cash["transfers"]
        )
    for number, move in enumerate(record["transfer_summary"]["transfers"]):
        gateway.transactions.append(
            operation(
                f"stress-bank-jan-{number}",
                move["amount_minor"],
                day=january,
                expense=by_id[move["account_from_id"]],
                income=by_id[move["account_to_id"]],
            )
        )
    await sync.sync(january)
    assert await waterfall.apply(
        january_plan, idempotency_key="stress-reconcile-jan", reconcile=True
    )

    async with database.transaction() as repo:
        snapshot = await read_cashflow_snapshot(repo, january)
        assert snapshot.pending_reimbursement_minor == max(0, await net_reimbursement(repo))
        assert await repo.get(audit_log, action="applied_receipt_revision_requires_review")
        assert await repo.get(audit_log, action="reconcile_closed_month")
        postings = defaultdict(list)
        for posting in await repo.rows(ledger_entries):
            postings[posting["year_month"], posting["envelope_id"]].append(as_posting(posting))
        states = await repo.rows(envelope_period_state)
        state_keys = {(row["year_month"], row["envelope_id"]) for row in states}
        assert state_keys.issuperset(key for key in postings if key[1] is not None)
        for row in states:
            totals = project_entries(postings[row["year_month"], row["envelope_id"]])
            assert totals[:3] == (
                row["allocated_minor"],
                row["spent_minor"],
                row["rollover_in_minor"],
            )
        assert all(
            row["pending_reimbursement_minor"] >= 0 for row in await repo.rows(budget_periods)
        )
        for plan in await repo.rows(allocation_plans):
            items = await repo.rows(
                allocation_plan_items, allocation_plan_items.c.plan_id == plan["id"]
            )
            assert sum(item["amount_minor"] for item in items) == plan["total_income_minor"]
            cash = plan["transfer_summary"]
            assert all(
                move["account_from_id"] != move["account_to_id"] for move in cash["transfers"]
            )
            delta = sum(move["amount_minor"] for move in cash["transfers"] + cash["retained"])
            forward = sum(
                move["reimbursement_minor"]
                for move in cash["transfers"]
                if not move["reimbursement_netted"]
            )
            reverse = cash["reimbursement_minor"] - forward
            assert (
                delta - forward + reverse + cash.get("income_reimbursement_minor", 0)
                == plan["total_income_minor"]
            )


async def test_shared_telegram_command_and_queue_stress(database, runtime):
    app, transport, gateway, driver = runtime
    app.allowed_user_ids = frozenset({OWNER, MARINA})
    app.user_names = {OWNER: "Иван", MARINA: "Анна"}
    app.clock = lambda: datetime(2026, 12, 2, 12, tzinfo=UTC)
    driver.dispatcher = app.dispatcher()
    for chat in (OWNER, MARINA):
        await driver.message(chat, "/start")
    pins = dict(transport.pinned)
    gateway.items = [
        transaction(f"queue-{i}", app.today(), 40_000 + i, payee=f"Операция {i}")
        for i in range(1, 5)
    ]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    await driver.message(OWNER, "/review")
    await driver.message(MARINA, "/review")
    queue_ids = {chat: chat_card(transport, chat, "Выбрать категорию")[0] for chat in pins}

    for index in range(1, 5):
        selections = []
        for chat, label in ((OWNER, "Продукты"), (MARINA, "Кафе")):
            message, choose = chat_card(transport, chat, "Выбрать категорию")
            assert message == queue_ids[chat]
            assert f"Операция {index}" in transport.messages[chat, message][0]
            await driver.callback(chat, message, choose)
            selections.append((chat, *chat_card(transport, chat, label)))
        callback_ids = await asyncio.gather(*(driver.callback(*item) for item in selections))
        answers = [
            entry[2]
            for entry in transport.calls
            if entry[0] == "answer" and entry[1] in callback_ids
        ]
        assert len(answers) == 2 and sum("Уже разобрал" in answer for answer in answers) == 1
        assert len(await records(database, ledger_entries, entry_type="expense")) == index
    assert all(
        (chat, message_id) not in transport.messages for chat, message_id in queue_ids.items()
    )
    await driver.message(OWNER, "/last")
    await driver.message(OWNER, "/new")
    await driver.message(OWNER, "/help")
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-11"])
    for chat in (OWNER, MARINA):
        await driver.message(chat, "/close_month 2026-11")
    month_cards = {chat: chat_card(transport, chat, "✓ Закрыть месяц") for chat in pins}
    await driver.callback(OWNER, *month_cards[OWNER])
    assert all(
        (chat, message_id) not in transport.messages
        for chat, (message_id, _) in month_cards.items()
    )
    assert len(await records(database, audit_log, action="close_month")) == 1
    old = await app.client.send(OWNER, "✓ Закрыт месяц 2026-11", kind="text")
    await driver.message(OWNER, "/clean")
    assert (OWNER, old) not in transport.messages and pins == transport.pinned
    for chat, message in queue_ids.items():
        rows = await records(database, telegram_messages, chat_id=chat, telegram_message_id=message)
        assert sum(row["direction"] == "outbound" for row in rows) == 1
        assert sum(row["direction"] == "edited" for row in rows) >= 4


async def test_all_assistant_tools_and_concurrent_goal_confirmation(database, ai_data):
    operation_id = ai_data["tx"]
    tools = (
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
            amount_minor=5000,
            date="2026-12-06",
            target_envelope_slug="groceries",
        ),
        call("simulate_income_change", income_slug="lease", new_amount_minor=0, delay_days=4),
        call("propose_one_off_goal", name="Подарки", amount_minor=5000, target_month="2026-12"),
        call(
            "propose_tx_classification",
            raw_tx_id=operation_id,
            envelope_slug="groceries",
            split_items=None,
        ),
    )
    assistant = make_ai(database, FakeLLM([Completion(calls=tools), Completion("План готов")]))
    session = uuid4()
    result = await assistant.answer(
        "Проверь план", session_id=session, reply_raw_tx_id=operation_id
    )
    try:
        assert result.text == "План готов"
        async with database.transaction() as repo:
            interaction = await repo.get(ai_interactions, id=result.interaction_id)
            assert len(interaction["tool_calls"]) == len(interaction["tool_results"]) == 7
            assert all("error" not in item["data"] for item in interaction["tool_results"])
            assert not await repo.rows(one_off_goals)
            assert not await repo.rows(ledger_entries)
        goal, classification = result.drafts
        applied = await asyncio.gather(
            *(
                assistant.confirm_draft(goal.interaction_id, goal.index, session_id=session)
                for _ in range(8)
            )
        )
        assert applied.count(True) == 1
        assert await assistant.confirm_draft(
            classification.interaction_id, classification.index, session_id=session
        )
    finally:
        await assistant.aclose()
