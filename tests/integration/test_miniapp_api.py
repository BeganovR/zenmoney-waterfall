import asyncio
import hmac
import json
import time
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlencode

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from structlog.testing import capture_logs

from app import worker
from app.application.budget_service import BudgetReadService, audit_account_balances
from app.application.dashboard_service import DashboardService
from app.application.ledger_store import audit, ensure_states, write_postings
from app.application.review_service import ReviewService
from app.application.waterfall_service import WaterfallService, read_cashflow_snapshot
from app.domain.ledger import Posting
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    allocation_plan_items,
    allocation_plans,
    audit_log,
    budget_periods,
    envelope_period_state,
    envelopes,
    income_sources,
    ledger_entries,
    merchant_rules,
    one_off_goals,
    raw_transactions,
    sync_state,
    timeline_overrides,
)
from app.interfaces.api.auth import WebAppAuth
from app.interfaces.api.main import create_app

pytestmark = pytest.mark.integration
TODAY = date(2026, 12, 1)


@pytest.fixture
async def configured(database):
    async with database.transaction() as repo:
        data = {}
        for key, roles, balance, archived in (
            ("gateway", ("gateway", "sinking_funds"), 5_000, False),
            ("daily", ("daily_card",), 10_000, False),
            ("savings", ("savings",), 35_000, False),
            ("archived", (), 0, True),
        ):
            account = await repo.insert(
                accounts,
                title=key,
                institution="Банк Шлюза" if key == "gateway" else None,
                zenmoney_account_id=f"test:{key}",
                current_balance_minor=balance,
                is_archived=archived,
                is_active=not archived,
            )
            data[key] = account["id"]
            for role in roles:
                await repo.insert(
                    account_role_bindings, account_id=account["id"], role=role, is_primary=True
                )
        for key, layer, role, plan, control, due in (
            ("bill", "mandatory", "gateway", 20_000, "by_date", 4),
            ("spend", "daily", "daily_card", 0, "monthly_soft_weekly", None),
            ("fund", "sinking_fund", "sinking_funds", 10_000, "accumulating", None),
        ):
            item = await repo.insert(
                envelopes,
                slug=key,
                name=key,
                layer=layer,
                account_role=role,
                monthly_plan_minor=plan,
                control_mode=control,
                due_day=due,
                priority=1,
            )
            data[key] = item["id"]
        income = await repo.insert(
            income_sources,
            slug="income",
            name="Зарплата",
            expected_day=3,
            expected_amount_minor=100_000,
        )
        data["income"] = income["id"]
        await repo.insert(
            income_sources,
            slug="optional",
            name="Другой доход",
            expected_day=2,
            expected_amount_minor=25_000,
            is_reliable=False,
        )
        known_rule = await repo.insert(
            merchant_rules,
            pattern="Магазин",
            match_type="exact",
            action="classify",
            target_envelope_id=data["spend"],
            never_auto_approve=True,
        )
        editable_rule = await repo.insert(
            merchant_rules,
            pattern="Такси",
            match_type="exact",
            action="classify",
            target_envelope_id=data["spend"],
        )
        data.update(rule=known_rule["id"], editable_rule=editable_rule["id"])
    return data


@pytest.fixture
async def client(database):
    application = create_app(
        database,
        auth=WebAppAuth(environment="test", dev_bypass=True),
        today=lambda: TODAY,
    )
    transport = ASGITransport(app=application, client=("127.0.0.1", 9001))
    async with AsyncClient(
        transport=transport, base_url="http://localhost", headers={"X-Local-Dev-Auth": "1"}
    ) as api:
        yield api


def _event(timeline, key):
    return next(
        event for window in timeline["windows"] for event in window["events"] if event["id"] == key
    )


@pytest.mark.parametrize(
    ("account", "mode", "delta", "spent", "posting"),
    [
        ("daily", "allocate_envelope", 4125, 0, "allocation"),
        ("daily", "allocate_envelope", 4125, 500, "allocation"),
        ("daily", "adjust_buffer", 4125, 0, "adjustment"),
        ("gateway", "adjust_buffer", -4125, 0, "adjustment"),
        ("savings", "adjust_buffer", 4125, 0, "savings_in"),
    ],
)
async def test_reconcile_account(
    database, configured, client, account, mode, delta, spent, posting
):
    account_id = configured[account]
    daily = configured["spend"]
    async with database.transaction() as repo:
        await repo.update(
            accounts, accounts.c.id == account_id, current_balance_minor=-spent if spent else delta
        )
        await ensure_states(repo, ["2026-12"])
        if account == "gateway":
            audits = await audit_account_balances(repo, TODAY)
            daily_account = next(
                item for item in audits.accounts if item.account_id == configured["daily"]
            )
            await repo.update(
                accounts,
                accounts.c.id == daily_account.account_id,
                current_balance_minor=daily_account.budget_minor,
            )
        if spent:
            audit_id = await audit(
                repo, actor="user", entity_type="test", entity_id=1, action="spend"
            )
            await write_postings(
                repo, [Posting("expense", spent, envelope_id=daily)], audit_id=audit_id, day=TODAY
            )
    if spent:
        plan = (await client.get("/api/plan")).json()
        account_row = next(row for row in plan["accounts"] if row["id"] == account_id)
        assert account_row["balance_audit"]["difference_minor"] == 0
        assert account_row["balance_audit"]["status"] == "balanced"
        assert any(
            row["label"] == "Перерасход конвертов" and row["amount_minor"] == -spent
            for row in account_row["breakdown"]
        )
        async with database.transaction() as repo:
            await repo.update(
                accounts, accounts.c.id == account_id, current_balance_minor=delta - spent
            )
    path = f"/api/plan/accounts/{account_id}/reconcile"
    body = {"mode": mode}
    if mode == "allocate_envelope":
        body["envelope_id"] = daily
    responses = await asyncio.gather(
        client.post(path, json=body, headers={"X-Idempotency-Key": "reconcile"}),
        client.post(path, json=body, headers={"Idempotency-Key": "reconcile"}),
    )
    for response in responses:
        assert response.status_code == 200, response.text
        plan = response.json()
        check = next(row["balance_audit"] for row in plan["accounts"] if row["id"] == account_id)
        assert (check["status"], check["difference_minor"]) == ("balanced", 0)
        assert plan["reconciliation_amount_minor"] == delta
        item = next(row for row in plan["envelopes"] if row["id"] == daily)
        assert item["allocated_minor"] == (delta if mode == "allocate_envelope" else 0)
    assert (await client.post(path, json=body)).json()["reconciliation_amount_minor"] == 0
    async with database.transaction() as repo:
        entries = await repo.rows(
            ledger_entries,
            ledger_entries.c.entry_type == posting,
            ledger_entries.c.amount_minor == delta,
        )
        assert len(entries) == 1


async def test_reconcile_requires_empty_review_queue(database, configured, client):
    daily = configured["daily"]
    async with database.transaction() as repo:
        await repo.insert(
            raw_transactions,
            zenmoney_tx_id="pending-reconcile",
            tx_date=TODAY,
            tx_type="expense",
            account_from_id=daily,
            outcome_minor=515,
            review_status="pending_review",
            ingested_live=True,
            raw_json={},
        )
    response = await client.post(
        f"/api/plan/accounts/{daily}/reconcile", json={"mode": "adjust_buffer"}
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "Сначала разберите операции в Telegram"


async def test_mirror_discrepancy_blocks_envelope_allocation(database, configured, client):
    daily, gateway = configured["daily"], configured["gateway"]
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        log = await audit(repo, actor="user", entity_type="test", entity_id=1, action="reserve")
        await write_postings(
            repo,
            [
                Posting("allocation", 500_000, envelope_id=configured["bill"]),
                Posting("adjustment", -347_700, projection_entry_type="reimbursement_accrued"),
            ],
            audit_id=log,
            day=TODAY,
        )
        for account_id, balance in ((daily, 347_700), (gateway, 152_500)):
            await repo.update(accounts, accounts.c.id == account_id, current_balance_minor=balance)
        purchase = await repo.insert(
            raw_transactions,
            zenmoney_tx_id="mirror-purchase",
            tx_date=TODAY,
            tx_type="expense",
            account_from_id=daily,
            outcome_minor=22_700,
            review_status="confirmed",
            ingested_live=True,
            raw_json={},
        )
        transfer = await repo.insert(
            raw_transactions,
            zenmoney_tx_id="mirror-transfer",
            tx_date=TODAY,
            tx_type="transfer",
            account_from_id=gateway,
            account_to_id=daily,
            outcome_minor=22_700,
            income_minor=22_700,
            review_status="ignored",
            ingested_live=True,
            raw_json={},
        )
        await write_postings(
            repo,
            [Posting("reimbursement_accrued", 22_700, envelope_id=configured["fund"])],
            audit_id=log,
            day=TODAY,
            raw_tx_id=purchase["id"],
            batch="purchase",
        )
        await audit(
            repo,
            actor="system_sync",
            entity_type="raw_transaction",
            entity_id=transfer["id"],
            action="defer_card_reimbursement",
            after={"expense_ids": [purchase["id"]]},
            key=f"transfer-controller:defer:{transfer['id']}:22700:{daily}",
        )
    plan = (await client.get("/api/plan")).json()
    by_id = {item["id"]: item for item in plan["accounts"]}
    assert plan["net_reimbursement_minor"] == -325_000
    assert plan["reimbursement_transfers"] == [
        {
            "raw_tx_id": transfer["id"],
            "purchases": [{"id": purchase["id"], "date": TODAY.isoformat(), "name": "Покупка"}],
            "date": TODAY.isoformat(),
            "amount_minor": 22_700,
            "direction": "gateway_to_card",
        }
    ]
    assert by_id[daily]["balance_audit"]["difference_minor"] == 22_700
    assert by_id[gateway]["balance_audit"]["difference_minor"] == -22_500
    for account_id in (daily, gateway):
        assert by_id[account_id]["balance_audit"]["mirror_discrepancy"] is True
    assert "проверьте переводы" in by_id[daily]["balance_audit"]["hint"]
    assert all(row["label"] != "Нераспределённый остаток" for row in by_id[daily]["breakdown"])
    response = await client.post(
        f"/api/plan/accounts/{daily}/reconcile",
        json={"mode": "allocate_envelope", "envelope_id": configured["spend"]},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "Сначала проверьте переводы между Картой и Шлюзом"


async def test_goal_breakdown_preserves_effect_of_reversals(database, configured, client):
    created = await client.post(
        "/api/goals",
        json={"name": "Подарки", "target_month": "2026-12", "target_amount_minor": 2_000_000},
    )
    goal_id = created.json()["id"]
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        log = await audit(repo, actor="user", entity_type="test", entity_id=goal_id, action="gifts")
        await write_postings(
            repo,
            [
                Posting("allocation", 2_000_000, goal_id=goal_id),
                Posting("expense", 1_250_000, goal_id=goal_id),
                Posting("refund", -325_000, goal_id=goal_id),
                Posting("refund", -12_300, goal_id=goal_id),
            ],
            audit_id=log,
            day=TODAY,
        )
        erroneous = await repo.get(ledger_entries, idempotency_key=f"{log}::3")
        await write_postings(
            repo,
            [
                Posting(
                    "reversal",
                    12_300,
                    goal_id=goal_id,
                    reverses_entry_id=erroneous["id"],
                    projection_entry_type="refund",
                )
            ],
            audit_id=log,
            day=TODAY,
            batch="correction",
        )
    for endpoint in ("/api/plan", "/api/snapshot"):
        response = await client.get(endpoint)
        assert response.status_code == 200
        (goal,) = response.json()["goals"]
        assert (
            goal["funded_minor"],
            goal["gross_spent_minor"],
            goal["refunded_minor"],
            goal["spent_minor"],
        ) == (2_000_000, 1_250_000, 325_000, 925_000)


async def test_account_balance_audit_and_manual_sync(database, configured, client, monkeypatch):
    calls = []

    async def sync(db, day, max_age_seconds=15):
        assert db is database
        calls.append((day, max_age_seconds))
        return True

    monkeypatch.setattr("app.interfaces.api.main.ensure_fresh_sync", sync)
    assert (await client.post("/api/plan/sync")).json() == {"synced": True}
    assert calls == [(TODAY, 0)]
    assert (await client.post("/api/plan/sync", headers={"X-Refresh-Mode": "opening"})).json() == {
        "synced": True
    }
    assert calls[-1] == (TODAY, 15)
    response = await client.post(
        "/api/goals",
        json={"name": "Подарки", "target_month": "2026-12", "target_amount_minor": 4_000},
    )
    assert response.status_code == 201
    goal = response.json()["id"]
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        audit_id = await audit(repo, actor="user", entity_type="test", entity_id=1, action="fund")
        await write_postings(
            repo,
            [
                Posting("allocation", 13_000, envelope_id=configured["spend"]),
                Posting("expense", 1_000, envelope_id=configured["spend"]),
                Posting("allocation", 1_000, envelope_id=configured["bill"]),
                Posting("allocation", 1_000, envelope_id=configured["fund"]),
                Posting("allocation", 2_000, goal_id=goal),
                Posting("reimbursement_accrued", 2_000, envelope_id=configured["fund"]),
                Posting("allocation", 850, note="gateway_gap_reserve"),
                Posting("savings_in", 35_000, note="savings"),
            ],
            audit_id=audit_id,
            day=TODAY,
        )
    result = (await client.get("/api/plan")).json()
    timeline = (await client.get("/api/timeline")).json()
    assert timeline["net_reimbursement_minor"] == 2_000
    assert timeline["minimum_balance_date"] is not None
    assert "minimum_balance_event_name" in timeline
    assert {"name": "Подарки", "amount_minor": 2_000} in timeline["gateway_reserved_items"]
    accounts_by_title = {
        account["title"]: account["balance_audit"] for account in result["accounts"]
    }
    assert accounts_by_title["daily"]["budget_minor"] == 10_000
    assert accounts_by_title["daily"]["status"] == "reimbursement_pending"
    assert accounts_by_title["daily"]["hint"] == "20 ₽ к возврату со Шлюза"
    assert accounts_by_title["gateway"] == {
        "account_id": configured["gateway"],
        "title": "gateway",
        "bank_minor": 5_000,
        "budget_minor": 6_850,
        "difference_minor": -1_850,
        "related_operations": [],
        "status": "discrepancy",
        "mirror_discrepancy": False,
        "hint": "Проверьте оплаты без резерва и переводы между счетами.",
        "components_minor": {
            "mandatory": 1_000,
            "funds": 1_000,
            "goals": 2_000,
            "reimbursement": 2_000,
            "gap_reserve": 850,
        },
    }
    accounts = {account["title"]: account for account in result["accounts"]}
    assert accounts["gateway"]["breakdown"] == [
        {"label": "Разовые цели", "amount_minor": 2_000, "detail": "Подарки"},
        {"label": "Обязательные счета", "amount_minor": 1_000, "detail": "bill"},
        {"label": "Фонды редких трат", "amount_minor": 1_000, "detail": "fund"},
        {"label": "Резерв под разовые расходы", "amount_minor": 850, "detail": ""},
        {"label": "Вернуть на карту", "amount_minor": 2_000, "detail": ""},
    ]
    assert accounts["daily"]["breakdown"] == [
        {"label": "Оплачено за Шлюз/Фонды", "amount_minor": -2_000, "detail": ""},
        {"label": "Повседневные конверты", "amount_minor": 12_000, "detail": "1 конверт"},
    ]
    assert accounts["savings"]["breakdown"] == [
        {"label": "Накоплено по журналу", "amount_minor": 35_000, "detail": ""}
    ]
    assert accounts_by_title["savings"]["status"] == "balanced"
    assert accounts_by_title["archived"] is None
    dashboard = await DashboardService(database).read(TODAY)
    assert dashboard.needs_balance_check
    assert dashboard.gateway_components_minor == accounts_by_title["gateway"]["components_minor"]
    assert dashboard.net_reimbursement_minor == 2_000

    async with database.transaction() as repo:
        await repo.insert(
            raw_transactions,
            zenmoney_tx_id="unreviewed",
            tx_date=TODAY,
            tx_type="expense",
            outcome_minor=150,
            account_from_id=configured["gateway"],
            review_status="pending_review",
            ingested_live=True,
            raw_json={},
        )
    pending = (await client.get("/api/plan")).json()
    assert pending["balance_review_count"] == 1
    gateway_check = next(
        row["balance_audit"] for row in pending["accounts"] if row["title"] == "gateway"
    )
    assert gateway_check["status"] == "pending_review"
    assert gateway_check["hint"].startswith("Разберите операции в Telegram")
    assert not (await DashboardService(database).read(TODAY)).needs_balance_check


@pytest.mark.parametrize("missing", [0, 20_000])
async def test_timeline_lists_only_rollover_bill_shortfall(database, configured, client, missing):
    day = date(2026, 12, 5)
    goal = (
        await client.post(
            "/api/goals",
            json={"name": "Подарки", "target_month": "2026-12", "target_amount_minor": 2_000_000},
        )
    ).json()
    async with database.transaction() as repo:
        await repo.update(
            envelopes,
            envelopes.c.id == configured["bill"],
            slug="subscriptions",
            name="Подписки",
            rollover=True,
            due_day=2,
            monthly_plan_minor=87_000,
        )
        await repo.update(
            accounts, accounts.c.id == configured["gateway"], current_balance_minor=2_887_000
        )
        await ensure_states(repo, ["2026-11", "2026-12"])
        audit_id = await audit(
            repo, actor="user", entity_type="test", entity_id=1, action="reserve"
        )
        await write_postings(
            repo,
            [
                Posting(
                    "allocation",
                    80_000 - missing,
                    envelope_id=configured["bill"],
                    year_month="2026-11",
                ),
                Posting("allocation", 7_000, envelope_id=configured["bill"]),
                Posting("allocation", 2_000_000, goal_id=goal["id"]),
                Posting(
                    "adjustment",
                    -52_000,
                    envelope_id=configured["spend"],
                    projection_entry_type="reimbursement_accrued",
                ),
            ],
            audit_id=audit_id,
            day=day,
        )
    reader = BudgetReadService(database, today=lambda: day)
    result = await reader.timeline(days=1)
    assert result["available_gateway_minor"] == 800_000 + missing
    assert result["gateway_reserved_minor"] == 2_087_000 - missing
    assert result["gateway_reserved_items"] == [
        {"name": "Подарки", "amount_minor": 2_000_000},
        {"name": "Подписки", "amount_minor": 87_000 - missing},
    ]
    assert result["minimum_balance_date"] == day.isoformat()
    assert bool(result["minimum_balance_event_name"]) == bool(missing)
    assert result["net_reimbursement_minor"] == -52_000
    assert (
        result["available_gateway_minor"] + result["gateway_reserved_minor"]
        == result["gateway_balance_minor"]
    )
    assert result["minimum_balance_minor"] == 800_000
    assert result["windows"][0]["ending_balance_minor"] == 800_000
    listed = [
        event
        for window in result["windows"]
        for event in window["events"]
        if event["id"] == f"bill:{configured['bill']}:2026-12"
    ]
    if missing:
        assert len(listed) == 1
        assert listed[0]["amount_minor"] == -missing
        assert listed[0]["balance_minor"] == 800_000
    else:
        assert not listed
    view = await DashboardService(database).read(day)
    vps = [bill for bill in view.bills if bill.slug == "subscriptions" and bill.due.month == 12]
    if missing:
        assert len(vps) == 1
        assert vps[0].amount_minor == missing
        assert vps[0].status == "overdue" and listed[0]["overdue"]
    else:
        assert not vps
    plan = await reader.plan()
    bill = next(item for item in plan["envelopes"] if item["id"] == configured["bill"])
    assert bill["plan_snapshot_minor"] == 87_000
    assert bill["available_minor"] == 87_000 - missing


async def test_production_api_accepts_only_fresh_signed_init_data(database, configured):
    token = "synthetic:api-signature-test"
    owner = 1706
    now = int(time.time())
    key = hmac.digest(b"WebAppData", token.encode(), "sha256")

    def encoded(user_id, auth_date):
        fields = {"auth_date": str(auth_date), "user": json.dumps({"id": user_id})}
        content = "\n".join(f"{name}={fields[name]}" for name in sorted(fields))
        return urlencode({**fields, "hash": hmac.digest(key, content.encode(), "sha256").hex()})

    application = create_app(database, auth=WebAppAuth(token, owner), today=lambda: TODAY)
    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for data, status in (
            (encoded(owner, now), 200),
            (encoded(owner, now - 3601), 401),
            (encoded(owner + 1, now), 403),
        ):
            response = await client.get("/api/plan", headers={"X-Telegram-Init-Data": data})
            assert response.status_code == status
            assert response.headers["Cache-Control"] == "no-store"
        dev = await client.get("/api/plan", headers={"X-Local-Dev-Auth": "1"})
        assert dev.status_code == 401


async def test_timeline_counts_only_live_tracked_pending_operations(database, configured, client):
    async with database.transaction() as repo:
        for index, (live, deleted, account, review_status) in enumerate(
            (
                (True, False, configured["daily"], "pending_review"),
                (False, False, configured["daily"], "pending_review"),
                (True, True, configured["daily"], "pending_review"),
                (True, False, configured["archived"], "pending_review"),
                (True, False, configured["daily"], "ignored"),
            )
        ):
            await repo.insert(
                raw_transactions,
                zenmoney_tx_id=f"timeline-count-{index}",
                tx_date=TODAY,
                tx_type="expense",
                account_from_id=account,
                outcome_minor=10,
                ingested_live=live,
                is_deleted=deleted,
                review_status=review_status,
                raw_json={},
            )
    response = await client.get("/api/timeline")
    assert response.status_code == 200
    assert response.json()["pending_review_count"] == 1


async def test_budget_read_uses_cached_data_after_failed_refresh(
    database, configured, client, monkeypatch
):
    async with database.transaction() as repo:
        await repo.ensure(sync_state, conflict=("id",), id=1)
        await repo.update(
            sync_state,
            sync_state.c.id == 1,
            last_sync_at=datetime.now(UTC) - timedelta(minutes=1),
            last_sync_status="ok",
        )

    async def fail(db, day):
        raise ConnectionError("provider payload with private data")

    monkeypatch.setattr(worker, "is_sync_configured", lambda: True)
    monkeypatch.setattr(worker, "run_sync", fail)
    with capture_logs() as logs:
        synced = await client.post("/api/plan/sync")
        response = await client.get("/api/timeline")

    assert synced.status_code == 200
    assert synced.json() == {"synced": False}
    assert response.status_code == 200
    assert response.json()["gateway_balance_minor"] == 5_000
    assert {
        "event": "zenmoney_auto_sync_failed",
        "error": "ConnectionError",
        "log_level": "warning",
    } in logs


async def test_slow_zenmoney_does_not_block_budget_reads(database, configured, client, monkeypatch):
    finish = asyncio.Event()
    started = asyncio.Event()
    calls = []

    async def sync(db, day):
        calls.append(day)
        started.set()
        await finish.wait()
        async with db.transaction() as repo:
            await repo.update(
                accounts, accounts.c.id == configured["gateway"], current_balance_minor=25_000
            )
            await repo.ensure(sync_state, conflict=("id",), id=1)
            await repo.update(
                sync_state,
                sync_state.c.id == 1,
                last_sync_at=datetime.now(UTC),
                last_sync_status="ok",
            )

    monkeypatch.setattr(worker, "is_sync_configured", lambda: True)
    monkeypatch.setattr(worker, "run_sync", sync)
    unauthorized = await client.post("/api/plan/sync", headers={"X-Local-Dev-Auth": "0"})
    assert unauthorized.status_code == 401
    async with asyncio.timeout(5):
        timeline, plan = await asyncio.gather(client.get("/api/timeline"), client.get("/api/plan"))
        assert plan.status_code == timeline.status_code == 200
        assert timeline.json()["gateway_balance_minor"] == 5_000
        assert not calls
        sync_task = asyncio.create_task(client.post("/api/plan/sync"))
        try:
            await started.wait()
            timeline, plan = await asyncio.gather(
                client.get("/api/timeline"), client.get("/api/plan")
            )
            assert plan.status_code == timeline.status_code == 200
            assert timeline.json()["gateway_balance_minor"] == 5_000
            assert calls == [TODAY] and not sync_task.done()
        finally:
            finish.set()
            synced = await sync_task
        assert synced.status_code == 200
        assert synced.json() == {"synced": True}
        timeline = await client.get("/api/timeline")
        assert timeline.json()["gateway_balance_minor"] == 25_000
        assert calls == [TODAY]


async def test_timeline_delayed_income_paid_bill_and_future_expense(database, configured, client):
    assert (await client.get("/api/health")).json() == {"status": "ok"}
    income_id = f"income:{configured['income']}:2026-12"
    bill_id = f"bill:{configured['bill']}:2026-12"
    response = await client.get("/api/timeline")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    value = response.json()
    assert value["gateway_balance_minor"] == 5_000
    assert value["gateway_account_title"] == "gateway · Банк Шлюза"
    assert value["first_gap"] is None
    assert _event(value, bill_id)["covered_on"] == "2026-12-03"
    assert _event(value, bill_id)["amount_minor"] == -20_000
    assert value["windows"][0]["next_income_name"] == "Зарплата"
    assert value["windows"][0]["next_income_date"] == "2026-12-03"
    assert value["windows"][0]["end_date"] == "2026-12-02"
    assert value["windows"][-1]["next_income_name"] is None
    assert value["windows"][-1]["next_income_date"] is None
    assert any(window["end_date"] >= "2027-01-01" for window in value["windows"])
    response = await client.post(
        f"/api/timeline/events/{income_id}/reschedule",
        json={"date": "2026-12-07"},
    )
    assert response.status_code == 200, response.text
    value = response.json()
    assert value["first_gap"] == {"date": "2026-12-04", "amount_minor": 15_000}
    assert _event(value, income_id)["date"] == "2026-12-07"
    assert value["windows"][0]["next_income_date"] == "2026-12-07"
    assert _event(value, bill_id)["status"] == "shortfall"
    response = await client.post(f"/api/timeline/events/{bill_id}/mark-paid")
    assert response.status_code == 200 and response.json()["first_gap"] is None
    assert _event(response.json(), bill_id)["status"] == "paid"
    assert (
        await client.post(
            f"/api/timeline/events/{bill_id}/reschedule",
            json={"date": "2026-12-05"},
        )
    ).status_code == 409
    expense = {"name": "Ремонт", "date": "2026-12-02", "amount_minor": 9_000}
    headers = {"Idempotency-Key": "expense-1"}
    replies = await asyncio.gather(
        *(client.post("/api/timeline/expenses", json=expense, headers=headers) for _ in range(2))
    )
    assert [reply.status_code for reply in replies] == [201, 201]
    assert replies[0].json()["first_gap"] == {"date": "2026-12-02", "amount_minor": 4_000}
    assert any(
        event["description"] is None
        for window in replies[0].json()["windows"]
        for event in window["events"]
        if event["kind"] == "expense"
    )
    conflict = await client.post(
        "/api/timeline/expenses", json={**expense, "amount_minor": 9001}, headers=headers
    )
    assert conflict.status_code == 409
    async with database.transaction() as repo:
        assert len(await repo.rows(timeline_overrides)) == 3
        assert [
            row["action"] for row in await repo.rows(audit_log, order_by=(audit_log.c.id,))
        ] == [
            "reschedule",
            "mark_paid",
            "create_expense",
        ]
        assert not await repo.rows(ledger_entries)
        assert not await repo.rows(envelope_period_state)


async def test_plan_and_timeline_descriptions_use_slugs_and_group_same_day_income(
    database, configured, client
):
    async with database.transaction() as repo:
        for item, slug in {"bill": "subscriptions", "spend": "groceries", "fund": "travel"}.items():
            await repo.update(envelopes, envelopes.c.id == configured[item], slug=slug)
        await repo.update(
            income_sources, income_sources.c.id == configured["income"], slug="salary"
        )
        await repo.update(income_sources, income_sources.c.slug == "optional", slug="bonus")
        await repo.insert(
            income_sources,
            slug="stipend",
            name="Стипендия",
            expected_day=3,
            expected_amount_minor=50_000,
        )
        await repo.insert(
            income_sources,
            slug="inactive",
            name="Архивный доход",
            expected_day=3,
            expected_amount_minor=999_999,
            is_active=False,
        )
    value = (await client.get("/api/plan")).json()
    assert {
        row["name"]: (row["expected_amount_minor"], row["is_reliable"])
        for row in value["planning_income"]
    } == {
        "Зарплата": (100_000, True),
        "Другой доход": (25_000, False),
        "Стипендия": (50_000, True),
    }
    assert all(
        set(row) == {"id", "name", "expected_amount_minor", "is_reliable"}
        for row in value["planning_income"]
    )
    assert value["expected_reliable_income_minor"] == 150_000
    assert value["expected_optional_income_minor"] == 25_000
    snapshot = await client.get("/api/snapshot")
    assert snapshot.status_code == 200
    for budget in (value, snapshot.json()):
        assert budget["week_end_date"] == "2026-12-06"
        assert budget["month_end_date"] == "2026-12-31"
        assert budget["next_income_date"] == "2026-12-03"
        assert set(budget["next_income_name"].split(" + ")) == {"Зарплата", "Стипендия"}
    assert (await client.get("/api/snapshot?year_month=2026-13")).status_code == 422
    plan = {row["slug"]: row["description"] for row in value["envelopes"]}
    parts = next(
        row["description_items"] for row in value["envelopes"] if row["slug"] == "subscriptions"
    )
    assert parts == [
        "Облако · 300 ₽/мес",
        "Кино · 400 ₽/мес",
        "Остаток переносится на годовые сервисы в этом же конверте",
    ]
    assert plan["subscriptions"].startswith("Ежемесячные подписки")
    assert plan["groceries"].startswith("Супермаркеты")
    assert plan["travel"].startswith("Авиабилеты")

    timeline = (await client.get("/api/timeline")).json()
    bill = _event(timeline, f"bill:{configured['bill']}:2026-12")
    assert bill["description"] == plan["subscriptions"]
    assert bill["description_items"] == parts
    assert _event(timeline, f"income:{configured['income']}:2026-12")["description"].startswith(
        "Основной доход"
    )
    first = timeline["windows"][0]
    assert first["next_income_date"] == "2026-12-03"
    assert set(first["next_income_name"].split(" + ")) == {"Зарплата", "Стипендия"}
    (optional,) = first["events"]
    assert optional["description"].startswith("Дополнительный доход")


async def test_timeline_reschedule_and_mark_income_and_bill_persist(database, configured, client):
    due = {
        f"bill:{configured['bill']}:2026-12": "2026-12-05",
        f"income:{configured['income']}:2026-12": "2026-12-07",
    }
    for event_id, day in due.items():
        response = await client.post(
            f"/api/timeline/events/{event_id}/reschedule", json={"date": day}
        )
        assert response.status_code == 200
        saved = _event((await client.get("/api/timeline")).json(), event_id)
        assert saved["date"] == day and saved["editable"]
        response = await client.post(f"/api/timeline/events/{event_id}/mark-paid")
        assert response.status_code == 200
        saved = _event((await client.get("/api/timeline")).json(), event_id)
        assert saved["status"] == "paid" and not saved["editable"]
    after = await BudgetReadService(database, today=lambda: date(2026, 12, 8)).timeline(days=45)
    event_ids = {event["id"] for window in after["windows"] for event in window["events"]}
    assert not event_ids.intersection(due)


async def test_underfunded_bill_can_be_covered_without_conflicting_with_calendar(
    database, configured, client
):
    async with database.transaction() as repo:
        await repo.update(envelopes, envelopes.c.id == configured["bill"], slug="health_fixed")
        await repo.update(
            accounts, accounts.c.id == configured["gateway"], current_balance_minor=50_000
        )
        await ensure_states(repo, ["2026-12"])
        audit_id = await audit(
            repo, actor="user", entity_type="test", entity_id=1, action="reserve"
        )
        await write_postings(
            repo,
            [Posting("allocation", 5_000, envelope_id=configured["bill"])],
            audit_id=audit_id,
            day=TODAY,
        )
    timeline = (await client.get("/api/timeline")).json()
    event = _event(timeline, f"bill:{configured['bill']}:2026-12:1")
    plan = (await client.get("/api/plan")).json()
    envelope = next(item for item in plan["envelopes"] if item["id"] == configured["bill"])
    pin = await DashboardService(database).read(TODAY)
    assert pin.bills[0].status == event["status"] == "covered"
    assert pin.bills[0].name == event["name"] == envelope["name"] == "Здоровье"
    assert "Два регулярных платежа в месяц." in envelope["description"] == event["description"]
    assert envelope["description_items"] == event["description_items"] == []
    assert envelope["available_minor"] == 5_000
    assert envelope["plan_snapshot_minor"] == 20_000
    assert timeline["gateway_reserved_minor"] == 0
    assert timeline["gateway_account_institution"] == "Банк Шлюза"


async def test_health_second_installment_can_move_and_close_independently(
    database, configured, client
):
    health_id = configured["bill"]
    async with database.transaction() as repo:
        await repo.update(
            envelopes,
            envelopes.c.id == health_id,
            slug="health_fixed",
            due_day=7,
            monthly_plan_minor=1_500_000,
        )
        await repo.update(
            accounts, accounts.c.id == configured["gateway"], current_balance_minor=570_000
        )
        await repo.update(
            income_sources,
            income_sources.c.id == configured["income"],
            expected_day=18,
            expected_amount_minor=1_000_000,
        )
        await ensure_states(repo, ["2026-12"])
        audit_id = await audit(
            repo, actor="user", entity_type="test", entity_id=1, action="reserve"
        )
        await write_postings(
            repo,
            [
                Posting("allocation", 1_320_000, envelope_id=health_id),
                Posting("expense", 750_000, envelope_id=health_id),
            ],
            audit_id=audit_id,
            day=date(2026, 12, 7),
        )
    today = date(2026, 12, 10)
    reader = BudgetReadService(database, today=lambda: today)
    first = f"bill:{health_id}:2026-12:1"
    second = f"bill:{health_id}:2026-12:2"
    timeline = await reader.timeline(45)
    assert not any(
        event["id"] == first for window in timeline["windows"] for event in window["events"]
    )
    bill = _event(timeline, second)
    assert (bill["date"], bill["amount_minor"], bill["covered_on"]) == (
        "2026-12-21",
        -750_000,
        "2026-12-18",
    )
    assert not bill["overdue"]
    pin = await DashboardService(database).read(today)
    assert [(bill.due.day, bill.status) for bill in pin.bills if bill.due.month == 12] == [
        (21, "waiting")
    ]

    response = await client.post(
        f"/api/timeline/events/{second}/reschedule", json={"date": "2026-12-23"}
    )
    assert response.status_code == 200
    assert _event(await reader.timeline(45), second)["date"] == "2026-12-23"
    response = await client.post(f"/api/timeline/events/{second}/mark-paid")
    assert response.status_code == 200
    assert _event(await reader.timeline(45), second)["paid"]
    pin = await DashboardService(database).read(today)
    assert not any(bill.due.month == 12 for bill in pin.bills)


@pytest.mark.parametrize(
    ("income", "timeline_status", "pin_status"),
    [
        (100_000, "covered", "reserved"),
        (1_000, "shortfall", "shortfall"),
    ],
)
async def test_funded_bill_status_respects_its_own_reserve(
    database, configured, client, income, timeline_status, pin_status
):
    async with database.transaction() as repo:
        await repo.update(envelopes, envelopes.c.id == configured["bill"], due_day=2)
        await repo.update(
            income_sources,
            income_sources.c.id == configured["income"],
            expected_amount_minor=income,
        )
        await repo.update(
            accounts, accounts.c.id == configured["gateway"], current_balance_minor=25_000
        )
        gym = await repo.insert(
            envelopes,
            slug="test_gym",
            name="Спортзал",
            layer="mandatory",
            account_role="gateway",
            monthly_plan_minor=25_000,
            control_mode="by_date",
            due_day=21,
            priority=2,
        )
        await ensure_states(repo, ["2026-12"])
        audit_id = await audit(
            repo, actor="user", entity_type="test", entity_id=1, action="reserve"
        )
        await write_postings(
            repo,
            [Posting("allocation", 25_000, envelope_id=gym["id"])],
            audit_id=audit_id,
            day=TODAY,
        )
    timeline = (await client.get("/api/timeline")).json()
    event = _event(timeline, f"bill:{gym['id']}:2026-12")
    assert event["status"] == timeline_status
    assert event["covered_on"] == (None if timeline_status == "covered" else "2026-12-03")
    plan = (await client.get("/api/plan")).json()
    assert (
        next(item for item in plan["envelopes"] if item["id"] == gym["id"])["available_minor"]
        == 25_000
    )
    pin = await DashboardService(database).read(TODAY)
    bill = next(bill for bill in pin.bills if bill.name == "Спортзал")
    assert bill.status == pin_status


async def test_plan_weekly_remaining_switches_from_nominal_to_funded(database, configured, client):
    spend = configured["spend"]
    async with database.transaction() as repo:
        await repo.update(envelopes, envelopes.c.id == spend, monthly_plan_minor=3_100_000)
        await ensure_states(repo, ["2026-12"])
        audit_id = await audit(repo, actor="user", entity_type="test", entity_id=1, action="spend")
        await write_postings(
            repo,
            [Posting("expense", 4_198, envelope_id=spend, year_month="2026-12")],
            audit_id=audit_id,
            day=TODAY,
        )

    async def weekly_limit():
        plan = await client.get("/api/plan")
        assert plan.status_code == 200
        return next(item for item in plan.json()["envelopes"] if item["id"] == spend)

    before = await weekly_limit()
    assert before["available_minor"] == -4_198
    assert before["weekly_remaining_minor"] == 595_802
    async with database.transaction() as repo:
        audit_id = await audit(repo, actor="user", entity_type="test", entity_id=1, action="fund")
        await write_postings(
            repo,
            [Posting("allocation", 20_000, envelope_id=spend, year_month="2026-12")],
            audit_id=audit_id,
            day=TODAY,
        )
    after = await weekly_limit()
    assert after["weekly_remaining_minor"] == after["available_minor"] == 15_802


async def test_plan_edits_and_paid_bill_reach_waterfall(database, configured, client):
    data = configured
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-11", "2026-12", "2027-01"])
        await repo.update(
            budget_periods,
            budget_periods.c.year_month == "2026-11",
            status="closed",
            closed_at=func.now(),
        )
    assert (
        await client.patch(
            f"/api/envelopes/{data['bill']}",
            json={"monthly_plan_minor": 25_000, "due_day": 5},
        )
    ).status_code == 204
    assert (
        await client.patch(f"/api/envelopes/{data['bill']}", json={"due_day": None})
    ).status_code == 422
    assert (
        await client.patch(f"/api/envelopes/{data['bill']}", json={"monthly_plan_minor": 1.0})
    ).status_code == 422
    assert (
        await client.post(f"/api/timeline/events/bill:{data['bill']}:2026-12/mark-paid")
    ).status_code == 200
    goal = {
        "name": "Подарок",
        "target_month": "2026-12",
        "target_amount_minor": 19_000,
        "funding_mode": "asap",
    }
    creation = await client.post("/api/goals", json=goal, headers={"Idempotency-Key": "draft-1"})
    assert creation.status_code == 201, creation.text
    goal_id = creation.json()["id"]
    assert (
        await client.patch(f"/api/goals/{goal_id}", json={"target_amount_minor": 20_000})
    ).status_code == 204
    assert (
        await client.patch(f"/api/rules/{data['rule']}", json={"auto_approve": True})
    ).status_code == 409
    assert (
        await client.patch(f"/api/rules/{data['editable_rule']}", json={"auto_approve": True})
    ).status_code == 204
    plan = (await client.get("/api/plan")).json()
    assert plan["savings_balance_minor"] == 35_000
    assert (
        next(row for row in plan["envelopes"] if row["slug"] == "fund")["annual_target_minor"]
        == 120_000
    )
    assert plan["goals"][0]["target_amount_minor"] == 20_000
    assert any(rule["auto_approve"] for rule in plan["merchant_rules"])
    account_bindings = [
        {"account_id": data["gateway"], "role": "gateway", "is_primary": True},
        {"account_id": data["gateway"], "role": "sinking_funds", "is_primary": True},
        {"account_id": data["daily"], "role": "daily_card", "is_primary": True},
        {"account_id": data["savings"], "role": "savings", "is_primary": True},
    ]
    invalid = {**account_bindings[0], "account_id": data["archived"], "is_primary": False}
    assert (
        await client.put("/api/accounts/bindings", json={"bindings": [*account_bindings, invalid]})
    ).status_code == 422
    assert (
        await client.put("/api/accounts/bindings", json={"bindings": account_bindings})
    ).status_code == 204
    assert (await client.delete(f"/api/rules/{data['editable_rule']}")).status_code == 204
    assert (await client.delete(f"/api/goals/{goal_id}")).status_code == 204
    async with database.transaction() as repo:
        assert (
            await repo.get(account_role_bindings, account_id=data["archived"], role="ignored")
        ) is not None
        original = await repo.get(
            envelope_period_state, envelope_id=data["bill"], year_month="2026-11"
        )
        current = await repo.get(
            envelope_period_state, envelope_id=data["bill"], year_month="2026-12"
        )
        upcoming = await repo.get(
            envelope_period_state, envelope_id=data["bill"], year_month="2027-01"
        )
        assert original["plan_snapshot_minor"] == 20_000
        assert current["plan_snapshot_minor"] == upcoming["plan_snapshot_minor"] == 25_000
        raw = await repo.insert(
            raw_transactions,
            tx_date=TODAY,
            tx_type="income",
            income_minor=100_000,
            account_to_id=data["daily"],
            zenmoney_tx_id="cash-receipt",
            raw_json={},
        )
    await ReviewService(database).confirm_income(raw["id"], idempotency_key="receive-cash")
    plan_id = await WaterfallService(database).propose(
        [raw["id"]], as_of=TODAY, idempotency_key="make-plan"
    )
    async with database.transaction() as repo:
        line_items = await repo.rows(
            allocation_plan_items, allocation_plan_items.c.plan_id == plan_id
        )
        assert all(item["envelope_id"] != data["bill"] for item in line_items)
        assert {row["action"] for row in await repo.rows(audit_log)} >= {
            "update",
            "mark_paid",
            "create_goal",
            "update_goal",
            "delete_rule",
            "replace_bindings",
            "cancel_goal",
        }


async def test_goal_completion_removes_goal_from_active_api_plan(database, configured, client):
    creation = await client.post(
        "/api/goals",
        json={
            "name": "Подарки друзьям",
            "target_month": "2026-12",
            "target_amount_minor": 2_000_000,
        },
    )
    assert creation.status_code == 201, creation.text
    goal_id = creation.json()["id"]
    path = f"/api/goals/{goal_id}"
    plan = (await client.get("/api/plan")).json()
    (goal,) = plan["goals"]
    assert goal["id"] == goal_id
    assert goal["funded_minor"] == goal["spent_minor"] == 0
    for value in ("funded", "cancelled", None):
        assert (await client.patch(path, json={"status": value})).status_code == 422
    for _ in range(2):
        assert (await client.patch(path, json={"status": "completed"})).status_code == 204
    assert (await client.get("/api/plan")).json()["goals"] == []

    async with database.transaction() as repo:
        assert (await repo.get(one_off_goals, id=goal_id))["status"] == "completed"
        events = await repo.rows(audit_log, audit_log.c.action == "complete_goal")
        assert len(events) == 1
        assert events[0]["before_state"]["status"] == "active"
        assert events[0]["after_state"]["status"] == "completed"


async def test_cover_fund_deficit_from_goal_reserve(database, configured, client):
    response = await client.post(
        "/api/goals",
        json={
            "name": "Подарки друзьям",
            "target_month": "2026-12",
            "target_amount_minor": 160_000,
        },
    )
    assert response.status_code == 201
    goal_id = response.json()["id"]
    fund_id = configured["fund"]
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        await repo.update(one_off_goals, one_off_goals.c.id == goal_id, status="funded")
        audit_id = await audit(repo, actor="user", entity_type="test", entity_id=1, action="spend")
        await write_postings(
            repo,
            [
                Posting("allocation", 160_000, goal_id=goal_id, year_month="2026-12"),
                Posting("expense", 120_000, envelope_id=fund_id, year_month="2026-12"),
                Posting(
                    "reimbursement_accrued", 120_000, envelope_id=fund_id, year_month="2026-12"
                ),
            ],
            audit_id=audit_id,
            day=TODAY,
        )
    options = await client.get("/api/reallocate/options", params={"target_envelope_id": fund_id})
    assert options.status_code == 200
    assert options.json() == {
        "deficit_minor": 120_000,
        "sources": [
            {
                "kind": "goal",
                "id": goal_id,
                "name": "Подарки друзьям",
                "available_minor": 160_000,
            }
        ],
    }
    payload = {
        "target_envelope_id": fund_id,
        "source_kind": "goal",
        "source_id": goal_id,
        "amount_minor": 120_000,
    }
    headers = {"Idempotency-Key": "cover-fund-1"}
    for _ in range(2):
        moved = await client.post("/api/reallocate", json=payload, headers=headers)
        assert moved.status_code == 200, moved.text
        assert moved.json() == {"amount_minor": 120_000}
    changed = await client.post(
        "/api/reallocate", json={**payload, "amount_minor": 100_000}, headers=headers
    )
    assert changed.status_code == 409
    invalid = await client.post("/api/reallocate", json={**payload, "amount_minor": 0})
    assert invalid.status_code == 422
    plan = (await client.get("/api/plan")).json()
    assert next(row for row in plan["envelopes"] if row["id"] == fund_id)["available_minor"] == 0
    assert plan["goals"][0]["funded_minor"] == 40_000
    assert plan["goals"][0]["status"] == "active"
    assert plan["pending_reimbursement_minor"] == 120_000


async def test_manual_reimbursement_and_dry_runs(database, configured, client):
    data = configured
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        audit_id = await audit(
            repo, actor="user", entity_type="fixture", entity_id=1, action="test_spend"
        )
        await write_postings(
            repo,
            [Posting("reimbursement_accrued", 12_000, year_month="2026-12")],
            audit_id=audit_id,
            day=TODAY,
        )
        transfer = await repo.insert(
            raw_transactions,
            tx_date=TODAY,
            tx_type="transfer",
            outcome_minor=9_000,
            income_minor=9_000,
            account_from_id=data["gateway"],
            account_to_id=data["daily"],
            zenmoney_tx_id="reimbursement",
            raw_json={},
        )
        await repo.insert(
            raw_transactions,
            tx_date=TODAY,
            tx_type="transfer",
            outcome_minor=9_000,
            income_minor=9_000,
            account_from_id=data["gateway"],
            account_to_id=data["daily"],
            is_hold=True,
            zenmoney_tx_id="unsettled-reimbursement",
            raw_json={},
        )
    initial = (await client.get("/api/plan")).json()
    assert initial["pending_reimbursement_minor"] == 12_000
    assert [row["raw_tx_id"] for row in initial["reimbursement_transfers"]] == [transfer["id"]]
    responses = await asyncio.gather(
        *(
            client.post("/api/reimbursement/settle", json={"raw_tx_id": transfer["id"]})
            for _ in range(2)
        )
    )
    assert [response.json() for response in responses] == [{"settled_minor": 9_000}] * 2
    updated = (await client.get("/api/plan")).json()
    assert updated["pending_reimbursement_minor"] == 3_000
    assert updated["reimbursement_transfers"] == []
    reader = BudgetReadService(database, lambda: TODAY)
    delay = await reader.simulate_income_change("income", 100_000, 4)
    assert delay["projected_gap_minor"] > delay["baseline_gap_minor"]
    omitted = await reader.simulate_income_change("optional", 0, 0)
    assert omitted["savings_change_vs_receiving_optional_income_minor"] == -25_000
    simulated = await reader.simulate_expense(1000, TODAY, "fund")
    assert simulated["envelope_available_after_minor"] == -1000
    assert simulated["pending_reimbursement_change_minor"] == 1000
    async with database.transaction() as repo:
        assert await repo.session.scalar(select(func.count()).select_from(ledger_entries)) == 2
        assert await repo.session.scalar(select(func.count()).select_from(audit_log)) == 2
        assert (
            await repo.get(envelope_period_state, envelope_id=data["fund"], year_month="2026-12")
        )["spent_minor"] == 0


async def test_timeline_keeps_the_original_bill_deadline(database, configured):
    bill = configured["bill"]
    forecast_day = TODAY.replace(day=8)
    reader = BudgetReadService(database, lambda: forecast_day)
    deadline = _event(await reader.timeline(), f"bill:{bill}:2026-12")
    assert deadline["date"] == forecast_day.isoformat()
    assert deadline["due_on"] == "2026-12-04"
    assert deadline["overdue"] is True
    forthcoming = _event(await reader.timeline(), f"bill:{bill}:2027-01")
    assert forthcoming["due_on"] == forthcoming["date"] == "2027-01-04"
    assert forthcoming["overdue"] is False


async def test_fund_history_uses_cash_signs_and_omits_reimbursement(database, configured, client):
    fund = configured["fund"]
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        audit_id = await audit(repo, actor="user", entity_type="test", entity_id=1, action="spend")
        await write_postings(
            repo,
            [
                Posting("expense", 30_000, envelope_id=fund, year_month="2026-12"),
                Posting("reimbursement_accrued", 30_000, envelope_id=fund, year_month="2026-12"),
                Posting("refund", -4_500, envelope_id=fund, year_month="2026-12"),
            ],
            audit_id=audit_id,
            day=TODAY,
        )
    plan = (await client.get("/api/plan")).json()
    assert [(entry["effect"], entry["amount_minor"]) for entry in plan["fund_history"]] == [
        ("refund", 4_500),
        ("expense", -30_000),
    ]


async def test_reserved_cash_for_bills_takes_priority_over_reimbursement(database, configured):
    async with database.transaction() as repo:
        await repo.update(
            accounts,
            accounts.c.id == configured["gateway"],
            current_balance_minor=100_000,
        )
        await ensure_states(repo, ["2026-12"])
        aid = await audit(repo, actor="user", entity_type="test", entity_id=1, action="reserve")
        await write_postings(
            repo,
            (Posting("allocation", 100_000, year_month="2026-12"),),
            audit_id=aid,
            day=TODAY,
            note="gateway_gap_reserve",
        )
        await write_postings(
            repo,
            (Posting("reimbursement_accrued", 100_000, year_month="2026-12"),),
            audit_id=aid,
            day=TODAY,
            batch="reimbursement",
        )
        snapshot = await read_cashflow_snapshot(repo, TODAY)
    assert snapshot.gap_reserved_minor == 100_000
    assert snapshot.pending_reimbursement_minor == 100_000
    assert snapshot.reimbursement_for_transfer_minor == 0
    assert snapshot.gateway_free_minor == 0


@pytest.mark.parametrize(
    ("opening_cash", "expected_offset"), [(0, 0), (3_000, 3_000), (8_000, 5_000)]
)
async def test_planned_reimbursement_requires_available_cash(
    database, configured, opening_cash, expected_offset
):
    data = configured
    receipt_amount = 100_000
    async with database.transaction() as repo:
        await repo.update(envelopes, envelopes.c.id == data["spend"], monthly_plan_minor=4_000)
        await repo.update(
            accounts,
            accounts.c.id == data["gateway"],
            current_balance_minor=receipt_amount + opening_cash,
        )
        await ensure_states(repo, ["2026-12"])
        audit_id = await audit(repo, actor="user", entity_type="test", entity_id=1, action="spend")
        await write_postings(
            repo,
            [Posting("reimbursement_accrued", 5_000, year_month="2026-12")],
            audit_id=audit_id,
            day=TODAY,
        )
        raw = await repo.insert(
            raw_transactions,
            tx_date=TODAY,
            tx_type="income",
            income_minor=receipt_amount,
            account_to_id=data["gateway"],
            zenmoney_tx_id="cash-backing",
            raw_json={},
        )
    await ReviewService(database).confirm_income(raw["id"], idempotency_key="approve-backing")
    plan_id = await WaterfallService(database).propose(
        [raw["id"]], as_of=TODAY, idempotency_key="test-backing"
    )
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=plan_id)
        summary = plan["transfer_summary"]
        assert summary["reimbursement_minor"] == expected_offset
        moved = sum(transfer["amount_minor"] for transfer in summary["transfers"])
        assert moved <= receipt_amount + opening_cash


async def test_auxiliary_card_refund_and_partial_move(database, configured, client):
    async with database.transaction() as repo:
        extra = await repo.insert(
            accounts, title="Extra", zenmoney_account_id="test:extra", current_balance_minor=50000
        )
        await repo.insert(
            account_role_bindings, account_id=extra["id"], role="daily_card", is_primary=False
        )
        await repo.update(accounts, accounts.c.id == configured["daily"], current_balance_minor=0)
        refund = await repo.insert(
            raw_transactions,
            zenmoney_tx_id="extra-refund",
            tx_date=TODAY,
            tx_type="income",
            account_to_id=extra["id"],
            income_minor=50000,
            review_status="pending_review",
            ingested_live=True,
            raw_json={},
        )
    await ReviewService(database).confirm(
        refund["id"], {configured["spend"]: 50000}, action="refund", idempotency_key="refund"
    )
    for moved in (0, 20000):
        if moved:
            async with database.transaction() as repo:
                await repo.insert(
                    raw_transactions,
                    zenmoney_tx_id="extra-transfer",
                    tx_date=TODAY,
                    tx_type="transfer",
                    account_from_id=extra["id"],
                    account_to_id=configured["daily"],
                    outcome_minor=moved,
                    income_minor=moved,
                    review_status="ignored",
                    ingested_live=True,
                    raw_json={},
                )
                await repo.update(
                    accounts, accounts.c.id == extra["id"], current_balance_minor=50000 - moved
                )
                await repo.update(
                    accounts, accounts.c.id == configured["daily"], current_balance_minor=moved
                )
        data = (await client.get("/api/plan")).raise_for_status().json()
        daily = next(a for a in data["accounts"] if a["id"] == configured["daily"])
        assert daily["balance_audit"]["difference_minor"] == 0
        assert daily["balance_audit"]["components_minor"]["elsewhere"] == moved - 50000
        assert "Extra" in str(daily["breakdown"])


async def test_partial_transfer_continuation_is_bounded(database, configured, client):
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        log = await audit(
            repo, actor="user", entity_type="fixture", entity_id=1, action="test_spend"
        )
        await write_postings(
            repo,
            [Posting("reimbursement_accrued", 12000, year_month="2026-12")],
            audit_id=log,
            day=TODAY,
        )
        transfer = await repo.insert(
            raw_transactions,
            tx_date=TODAY,
            tx_type="transfer",
            outcome_minor=9000,
            income_minor=9000,
            account_from_id=configured["gateway"],
            account_to_id=configured["daily"],
            zenmoney_tx_id="partial",
            raw_json={},
        )
    path = "/api/reimbursement/settle"
    payload = {"raw_tx_id": transfer["id"], "amount_minor": 4000}
    for _ in range(2):
        assert (await client.post(path, json=payload)).json() == {"settled_minor": 4000}
    plan = (await client.get("/api/plan")).json()
    assert plan["pending_reimbursement_minor"] == 8000
    assert plan["reimbursement_transfers"][0]["amount_minor"] == 5000
    payload = {"raw_tx_id": transfer["id"], "previous_minor": 4000}
    for _ in range(2):
        assert (await client.post(path, json=payload)).json() == {"settled_minor": 5000}
    plan = (await client.get("/api/plan")).json()
    assert plan["pending_reimbursement_minor"] == 3000
    assert not plan["reimbursement_transfers"]


async def test_two_views_cannot_overwrite_budget(database, configured, client):
    path = "/api/goals"
    goal = (
        await client.post(
            path, json={"name": "Ужин", "target_month": "2026-12", "target_amount_minor": 20000}
        )
    ).json()["id"]
    path += f"/{goal}"
    plan = (await client.get("/api/plan")).json()
    version = plan["budget_version"]
    assert version == (await client.get("/api/timeline")).json()["budget_version"]
    headers = {"X-Budget-Version": version, "Idempotency-Key": "first"}
    for _ in range(2):
        result = await client.patch(path, json={"target_amount_minor": 25000}, headers=headers)
        assert result.status_code == 204
    stale = {"X-Budget-Version": version}
    assert (
        await client.patch(path, json={"name": "Еда", "target_amount_minor": 20000}, headers=stale)
    ).status_code == 409
    assert (await client.delete(path, headers=stale)).status_code == 409
    updated = (await client.get("/api/plan")).json()
    assert updated["budget_version"] != version
    assert next(g for g in updated["goals"] if g["id"] == goal)["target_amount_minor"] == 25000
    new = {"X-Budget-Version": updated["budget_version"]}
    results = await asyncio.gather(
        *(client.patch(path, json={"name": name}, headers=new) for name in ("Ужин дома", "Кафе"))
    )
    assert sorted(r.status_code for r in results) == [204, 409]


async def test_old_client_cannot_replace_versioned_budget(database, configured):
    api = create_app(
        database,
        auth=WebAppAuth(environment="test", dev_bypass=True),
        today=lambda: TODAY,
        require_budget_version=True,
    )
    transport = ASGITransport(app=api, client=("127.0.0.1", 9001))
    async with AsyncClient(
        transport=transport, base_url="http://localhost", headers={"X-Local-Dev-Auth": "1"}
    ) as client:
        data = {"name": "Расход", "date": TODAY.isoformat(), "amount_minor": 123456}
        assert (await client.post("/api/timeline/expenses", json=data)).status_code == 201
        calendar = (await client.get("/api/timeline")).json()
        event = next(e for w in calendar["windows"] for e in w["events"] if e["name"] == "Расход")
        path = "/api/timeline/expenses/" + event["id"]
        headers = {"X-Budget-Version": calendar["budget_version"]}
        assert (await client.patch(path, json={"amount_minor": 234567})).status_code == 409
        assert (
            await client.patch(path, json={"amount_minor": 234567}, headers=headers)
        ).status_code == 200
        assert (await client.patch(path, json=data, headers=headers)).status_code == 409
        assert (await client.delete(path, headers=headers)).status_code == 409
        assert (
            _event((await client.get("/api/timeline")).json(), event["id"])["amount_minor"]
            == -234567
        )


async def test_daily_deficit_partial_cover_stays_on_card(database, configured, client):
    target = configured["spend"]
    async with database.transaction() as repo:
        donor = await repo.insert(
            envelopes,
            slug="leisure",
            name="Досуг",
            layer="daily",
            account_role="daily_card",
            monthly_plan_minor=100000,
            control_mode="monthly",
            priority=4,
        )
        source = donor["id"]
        await ensure_states(repo, ["2026-12"])
        event = await audit(
            repo, actor="user", entity_type="test", entity_id=1, action="test_cover"
        )
        await write_postings(
            repo,
            [
                Posting("allocation", 100000, source),
                Posting("expense", 43200, source),
                Posting("expense", 56800, target),
                Posting("allocation", 99999, configured["fund"]),
            ],
            audit_id=event,
            day=TODAY,
        )
    url = f"/api/reallocate/options?target_envelope_id={target}"
    assert (await client.get(url)).json() == {
        "deficit_minor": 56800,
        "sources": [{"id": source, "kind": "daily", "name": "Досуг", "available_minor": 56800}],
    }
    payload = {
        "target_envelope_id": target,
        "source_kind": "daily",
        "source_id": source,
        "amount_minor": 20000,
    }
    for _ in range(2):
        response = await client.post(
            "/api/reallocate", json=payload, headers={"Idempotency-Key": "daily-partial-1"}
        )
        assert response.status_code == 200, response.text
    assert (await client.get(url)).json()["deficit_minor"] == 36800
    for invalid in (
        {"source_id": configured["fund"], "source_kind": "fund"},
        {"amount_minor": 36801},
        {"source_id": target},
    ):
        result = await client.post("/api/reallocate", json={**payload, **invalid})
        assert result.status_code == 409, result.text
    plan = (await client.get("/api/plan")).json()
    rows = {e["id"]: e for e in plan["envelopes"]}
    assert (
        rows[source]["plan_snapshot_minor"] == 80000
        and rows[source]["monthly_plan_minor"] == 100000
    )
    assert rows[source]["available_minor"] == 36800 and rows[target]["available_minor"] == -36800
    assert plan["net_reimbursement_minor"] == 0


async def test_interest_counts_once_and_reversal_removes_it(database, configured, client):
    account = configured["savings"]
    async with database.transaction() as repo:
        raw = await repo.insert(
            raw_transactions,
            zenmoney_tx_id="interest",
            tx_type="income",
            tx_date=TODAY,
            account_to_id=account,
            income_minor=2770,
            review_status="auto_processed",
            raw_json={},
        )
        await ensure_states(repo, ["2026-12"])
        event = await audit(
            repo,
            actor="user",
            entity_type="raw_transaction",
            entity_id=raw["id"],
            action="passive_income",
        )
        await write_postings(
            repo, [Posting("passive_income", 2770)], audit_id=event, day=TODAY, raw_tx_id=raw["id"]
        )

    async def income():
        plan = (await client.get("/api/plan")).json()
        return next(a for a in plan["accounts"] if a["id"] == account)["balance_audit"][
            "components_minor"
        ].get("passive_income", 0)

    assert await income() == 2770
    async with database.transaction() as repo:
        line = await repo.get(ledger_entries, raw_tx_id=raw["id"])
        await write_postings(
            repo,
            [
                Posting(
                    "reversal",
                    -2770,
                    reverses_entry_id=line["id"],
                    projection_entry_type="passive_income",
                )
            ],
            audit_id=event,
            day=TODAY,
            raw_tx_id=raw["id"],
            batch="reverse",
        )
    assert await income() == 0


async def test_custom_fund_and_preferred_goal_day(configured, client):
    body = {"name": "Велосипед", "monthly_plan_minor": 25000, "fund_limit_minor": 400000}
    headers = {"Idempotency-Key": "new-bike"}
    first = await client.post("/api/funds", json=body, headers=headers)
    assert first.status_code == 201
    assert (await client.post("/api/funds", json=body, headers=headers)).json() == first.json()
    assert (await client.post("/api/funds", json=body)).status_code == 409
    path = f"/api/envelopes/{first.json()['id']}"
    plan = (await client.get("/api/plan")).json()
    item = next(e for e in plan["envelopes"] if e["name"] == body["name"])
    assert item["fund_limit_minor"] == 400000 and item["available_minor"] == 0
    assert (await client.patch(path, json={"fund_limit_minor": 0})).status_code == 422
    assert (await client.patch(path, json={"fund_limit_minor": None})).status_code == 204
    goal = {
        "name": "Поездка",
        "target_month": "2027-02",
        "target_amount_minor": 100000,
        "preferred_day": 30,
    }
    assert (await client.post("/api/goals", json=goal)).status_code in (400, 422)
    goal["preferred_day"] = 9
    assert (await client.post("/api/goals", json=goal)).status_code == 201
    assert any(g["preferred_day"] == 9 for g in (await client.get("/api/plan")).json()["goals"])


async def test_goal_funded_from_carried_reserve_replay_and_unused_return(
    database, configured, client
):
    fund = configured["fund"]
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        event = await audit(repo, actor="user", entity_type="test", entity_id=1, action="prepare")
        await write_postings(
            repo,
            [
                Posting("rollover_in", 1700000, envelope_id=fund),
                Posting("allocation", 10000, envelope_id=fund),
            ],
            audit_id=event,
            day=TODAY,
        )
    before = (await client.get("/api/plan")).json()
    body = {
        "name": "Праздник",
        "target_month": "2026-12",
        "target_amount_minor": 2000000,
        "from_fund": {"fund_id": fund, "amount_minor": 1700000},
    }
    headers = {"Idempotency-Key": "gift-transfer", "X-Budget-Version": before["budget_version"]}
    response = await client.post("/api/goals", json=body, headers=headers)
    assert response.status_code == 201
    assert (await client.post("/api/goals", json=body, headers=headers)).json() == response.json()
    gid = response.json()["id"]
    path = f"/api/goals/{gid}"
    current = (await client.get("/api/plan")).json()
    goal = next(g for g in current["goals"] if g["id"] == gid)
    assert goal["funded_minor"] == 1700000 and goal["status"] == "active"
    donor = next(e for e in current["envelopes"] if e["id"] == fund)
    assert (
        donor["available_minor"] == 10000
        and donor["allocated_minor"] == 10000
        and donor["spent_minor"] == 0
    )
    assert before["month_result"] == current["month_result"]
    for old, new in zip(before["accounts"], current["accounts"], strict=True):
        if old["balance_audit"] is None:
            continue
        for key in ("bank_minor", "budget_minor", "difference_minor"):
            assert old["balance_audit"][key] == new["balance_audit"][key]
        if old["id"] == configured["gateway"]:
            parts = old["balance_audit"]["components_minor"]
            now = new["balance_audit"]["components_minor"]
            assert parts["funds"] - now["funds"] == now["goals"] - parts["goals"] == 1700000
    assert (
        await client.patch(path, json={"from_fund": {"fund_id": fund, "amount_minor": 10001}})
    ).status_code == 409
    assert (
        await client.patch(
            path,
            json={"from_fund": {"fund_id": fund, "amount_minor": 10000}},
            headers={"X-Budget-Version": before["budget_version"]},
        )
    ).status_code == 409
    assert (
        await client.patch(
            path,
            json={
                "target_amount_minor": 1710000,
                "from_fund": {"fund_id": fund, "amount_minor": 10000},
            },
        )
    ).status_code == 204
    assert (
        next(g for g in (await client.get("/api/plan")).json()["goals"] if g["id"] == gid)["status"]
        == "funded"
    )
    async with database.transaction() as repo:
        event = await audit(repo, actor="user", entity_type="test", entity_id=1, action="purchase")
        await write_postings(
            repo, [Posting("expense", 500000, goal_id=gid)], audit_id=event, day=TODAY
        )
    assert (await client.patch(path, json={"status": "completed"})).status_code == 204
    after = (await client.get("/api/plan")).json()
    assert next(e for e in after["envelopes"] if e["id"] == fund)["available_minor"] == 1210000
    assert (
        after["month_result"]["goal_spent_minor"]
        == before["month_result"]["goal_spent_minor"] + 500000
    )


async def test_mixed_goal_cancel_preserves_free_reserve(database, configured, client):
    fund = configured["fund"]
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        event = await audit(repo, actor="user", entity_type="test", entity_id=1, action="prepare")
        await write_postings(
            repo, [Posting("allocation", 10000, envelope_id=fund)], audit_id=event, day=TODAY
        )
    goal = (
        await client.post(
            "/api/goals",
            json={
                "name": "Тест",
                "target_month": "2026-12",
                "target_amount_minor": 15000,
                "from_fund": {"fund_id": fund, "amount_minor": 10000},
            },
        )
    ).json()["id"]
    async with database.transaction() as repo:
        event = await audit(repo, actor="user", entity_type="test", entity_id=1, action="topup")
        await write_postings(
            repo, [Posting("allocation", 5000, goal_id=goal)], audit_id=event, day=TODAY
        )
    for _ in range(2):
        assert (await client.delete(f"/api/goals/{goal}")).status_code == 204
    plan = (await client.get("/api/plan")).json()
    assert next(e for e in plan["envelopes"] if e["id"] == fund)["available_minor"] == 10000
    assert (
        next(a for a in plan["accounts"] if a["id"] == configured["gateway"])["balance_audit"][
            "components_minor"
        ]["released_goal"]
        == 5000
    )


async def test_fast_preview_is_authorized_consistent_and_independent_of_database(
    database, configured, monkeypatch
):
    day = TODAY
    api = create_app(
        database, auth=WebAppAuth(environment="test", dev_bypass=True), today=lambda: day
    )
    transport = ASGITransport(app=api, client=("127.0.0.1", 9001))
    async with AsyncClient(
        transport=transport, base_url="http://localhost", headers={"X-Local-Dev-Auth": "1"}
    ) as http:
        assert (await http.get("/api/preview")).status_code == 204
        async with api.router.lifespan_context(api):
            async with asyncio.timeout(6):
                while (r := await http.get("/api/preview")).status_code == 204:
                    await asyncio.sleep(0.03)
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
            assert r.headers["content-encoding"] == "gzip"
            assert r.json()["plan"] == (await http.get("/api/plan")).json()
            assert r.json()["timeline"] == (await http.get("/api/timeline")).json()
            assert (
                await http.get("/api/preview", headers={"X-Local-Dev-Auth": "0"})
            ).status_code == 401

            def unavailable():
                raise AssertionError("preview must not query the database")

            monkeypatch.setattr(database, "transaction", unavailable)
            assert (await http.get("/api/preview")).json() == r.json()
            day += timedelta(days=1)
            assert (await http.get("/api/preview")).status_code == 204


async def test_report_daily_balance_and_refund_statistics(database, configured, client):
    from app.application.budget_service import _savings_curve

    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        for n, value in enumerate([10000, 30000, -4000]):
            tx = await repo.insert(
                raw_transactions,
                zenmoney_tx_id=f"report-{n}",
                tx_date=TODAY,
                tx_type="expense" if value > 0 else "income",
                payee="Market",
                account_from_id=configured["daily"] if value > 0 else None,
                account_to_id=configured["daily"] if value < 0 else None,
                outcome_minor=max(0, value),
                income_minor=max(0, -value),
                raw_json={},
            )
            event = await audit(
                repo, actor="user", entity_type="test", entity_id=n + 1, action="prepare"
            )
            await write_postings(
                repo,
                [
                    Posting(
                        "expense" if value > 0 else "refund", value, envelope_id=configured["spend"]
                    )
                ],
                audit_id=event,
                day=TODAY,
                raw_tx_id=tx["id"],
            )
        assert await _savings_curve(
            repo, configured["daily"], 4000, TODAY - timedelta(days=1), TODAY
        ) == [40000, 40000, 4000]
    result = (await client.get("/api/plan")).json()
    assert result["month_result"]["spent_minor"] == 36000
    assert result["shops"] == [
        {"name": "market", "count": 2, "net": 36000, "id": configured["spend"], "gross": 40000}
    ]
    assert result["store_stats"]["largest"] == {"name": "market", "amount": 30000}
    assert result["store_stats"]["frequent"] == {"name": "market", "count": 2}


async def test_report_picker_reads_only_the_requested_period(database, configured, client):
    previous = (await client.get("/api/snapshot?year_month=2026-11")).json()
    assert previous["month_result"]["start"] == "2026-11-01"
    assert previous["month_result"]["through"] == "2026-11-30"
    current = (await client.get("/api/snapshot?year_month=2026-12")).json()
    assert current["month_result"]["through"] == TODAY.isoformat()
    future = (await client.get("/api/snapshot?year_month=2027-01")).json()
    assert "month_result" not in future


async def test_multi_cover_rejects_last_invalid_part_atomically_and_replays(
    database, configured, client
):
    target = configured["spend"]
    async with database.transaction() as repo:
        sources = []
        for n in (1, 2):
            s = await repo.insert(
                envelopes,
                slug=f"donor{n}",
                name=f"Источник {n}",
                layer="daily",
                account_role="daily_card",
                monthly_plan_minor=50000,
                control_mode="monthly",
                priority=20 + n,
            )
            sources.append(s["id"])
        await ensure_states(repo, ["2026-12"])
        event = await audit(
            repo, actor="user", entity_type="test", entity_id=1, action="test_cover"
        )
        await write_postings(
            repo,
            [
                Posting("allocation", 50000, sources[0]),
                Posting("allocation", 40000, sources[1]),
                Posting("expense", 80000, target),
            ],
            audit_id=event,
            day=TODAY,
        )
    url = "/api/reallocate/daily"
    options = f"/api/reallocate/options?target_envelope_id={target}"
    before = (await client.get(options)).json()

    def payload(other, amount):
        return {
            "target_envelope_id": target,
            "parts": [
                {"source_id": sources[0], "amount_minor": 40000},
                {"source_id": other, "amount_minor": amount},
            ],
        }

    for other, amount in [
        (sources[1], 40001),
        (sources[0], 1000),
        (configured["fund"], 1000),
        (target, 1),
        (sources[1], 0),
    ]:
        assert (await client.post(url, json=payload(other, amount))).status_code >= 400
        assert (await client.get(options)).json() == before
    headers = {
        "Idempotency-Key": "daily-multi-1",
        "X-Budget-Version": (await client.get("/api/plan")).json()["budget_version"],
    }
    for _ in range(2):
        result = await client.post(url, json=payload(sources[1], 40000), headers=headers)
        assert result.json() == {"amount_minor": 80000}
    assert (
        await client.post(url, json=payload(sources[1], 39999), headers=headers)
    ).status_code == 409
    assert (await client.get(options)).json()["deficit_minor"] == 0


async def test_report_splits_count_once_for_a_store(database, configured, client):
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        for n, amount in enumerate((111500, -400)):
            tx = await repo.insert(
                raw_transactions,
                zenmoney_tx_id=f"check-{n}",
                tx_date=TODAY,
                tx_type="expense" if amount > 0 else "income",
                payee="Маркет",
                account_from_id=configured["daily"] if amount > 0 else None,
                account_to_id=configured["daily"] if amount < 0 else None,
                outcome_minor=max(0, amount),
                income_minor=max(0, -amount),
                raw_json={},
            )
            event = await audit(
                repo, actor="user", entity_type="test", entity_id=n + 1, action="prepare"
            )
            parts = (
                [
                    Posting("expense", 50500, configured["spend"]),
                    Posting("expense", 61000, configured["fund"]),
                ]
                if amount > 0
                else [Posting("refund", amount, configured["spend"])]
            )
            await write_postings(repo, parts, audit_id=event, day=TODAY, raw_tx_id=tx["id"])
    result = (await client.get("/api/plan")).json()
    assert sum(x["count"] for x in result["shops"]) == 2
    assert result["merchants"] == [{"name": "маркет", "net": 111100, "count": 1, "gross": 111500}]
    assert result["store_stats"]["largest"]["amount"] == 111500


async def test_month_close_rechecks_pending_and_ignores_next_month(database, configured):
    from app.application.month_close_service import MonthCloseService, MonthNotReady

    closing = MonthCloseService(database)
    day = date(2027, 1, 1)
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-12"])
        tx = await repo.insert(
            raw_transactions,
            zenmoney_tx_id="before-close",
            tx_date=day,
            tx_type="expense",
            account_from_id=configured["daily"],
            outcome_minor=1500,
            income_minor=0,
            ingested_live=True,
            review_status="pending_review",
            raw_json={},
        )
    reader = BudgetReadService(database, lambda: day)
    assert (await reader.snapshot("2026-12"))["month_result"]["pending_count"] == 0
    assert (await reader.plan())["month_result"]["pending_count"] == 1
    preview = await closing.preview("2026-12", as_of=day)
    async with database.transaction() as repo:
        await repo.update(
            raw_transactions, raw_transactions.c.id == tx["id"], tx_date=date(2026, 12, 31)
        )
    with pytest.raises(MonthNotReady, match="/review"):
        await closing.close(
            "2026-12",
            as_of=day,
            idempotency_key="test-close",
            expected_fingerprint=preview.fingerprint,
        )
    async with database.transaction() as repo:
        assert (await repo.get(budget_periods, year_month="2026-12"))["status"] == "open"
        await repo.update(
            raw_transactions, raw_transactions.c.id == tx["id"], review_status="confirmed"
        )
        await repo.insert(
            allocation_plans,
            year_month="2026-12",
            total_income_minor=20000,
            window_end_date=day,
            transfer_summary={},
        )
    report = (await reader.snapshot("2026-12"))["month_result"]
    assert report["proposed_count"] == 1 and not report["pending_count"]
    with pytest.raises(MonthNotReady, match="план дохода"):
        await closing.preview("2026-12", as_of=day)


async def test_plan_known_one_off_adjustment_outside_timeline(database, configured, client):
    eid = configured["bill"]
    async with database.transaction() as repo:
        await repo.update(
            envelopes,
            envelopes.c.id == eid,
            slug="health_fixed",
            monthly_plan_minor=1500000,
            due_day=7,
        )
        await ensure_states(repo, ["2027-02"])
        await repo.update(
            envelope_period_state,
            envelope_period_state.c.envelope_id == eid,
            envelope_period_state.c.year_month == "2027-02",
            plan_snapshot_minor=750000,
        )
        await repo.insert(
            timeline_overrides,
            kind="bill",
            event_key=f"bill:{eid}:2027-02:0",
            scheduled_date=date(2027, 2, 23),
        )
    assert (await client.get("/api/plan")).json()["forecast_adjustments"] == {"2027-02": 750000}


async def test_open_sync_distinguishes_recent_success_from_error(database, monkeypatch):
    from zoneinfo import ZoneInfo

    from app import worker

    now = datetime.now(UTC)
    day = now.astimezone(ZoneInfo("Europe/Moscow")).date()
    calls = []

    async def sync(db, day):
        calls.append(day)

    monkeypatch.setattr(worker, "run_sync", sync)
    monkeypatch.setattr(worker, "is_sync_configured", lambda: True)
    async with database.transaction() as repo:
        await repo.ensure(sync_state, conflict=("id",), id=1)
        await repo.update(sync_state, sync_state.c.id == 1, last_sync_at=now, last_sync_status="ok")
    assert await worker.ensure_fresh_sync(database, day)
    assert not calls
    async with database.transaction() as repo:
        await repo.update(sync_state, sync_state.c.id == 1, last_sync_status="error")
    assert not await worker.ensure_fresh_sync(database, day)
    assert not calls
    assert await worker.ensure_fresh_sync(database, day, max_age_seconds=0)
    assert calls == [day]


async def test_month_health_uses_real_period_and_snapshot_not_current_limits(
    database, configured, client
):
    async with database.transaction() as repo:
        await ensure_states(repo, ["2026-11"])
        await repo.update(
            budget_periods,
            budget_periods.c.year_month == "2026-11",
            status="closed",
            closed_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        await repo.update(
            envelopes, envelopes.c.id == configured["bill"], monthly_plan_minor=44_100
        )
    past = (await client.get("/api/snapshot?year_month=2026-11")).json()
    current = (await client.get("/api/plan")).json()
    assert "planning_income" not in past
    assert past["month_result"]["closed"] is True
    assert current["month_result"]["closed"] is False
    assert (
        current["month_result"]["pending_count"] == current["month_result"]["proposed_count"] == 0
    )
    before, after = [
        next(e for e in view["envelopes"] if e["id"] == configured["bill"])
        for view in (past, current)
    ]
    assert before["has_month_plan"] and before["plan_snapshot_minor"] == 20_000
    assert not after["has_month_plan"] and after["monthly_plan_minor"] == 44_100
