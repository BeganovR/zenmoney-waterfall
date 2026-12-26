import asyncio
from argparse import Namespace
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from test_application_services import Gateway, configure, operation, state, tx_id

from app import cli
from app.application.baseline_service import BaselineService
from app.application.ledger_store import net_reimbursement
from app.application.review_service import ReviewService
from app.application.waterfall_service import WaterfallService
from app.infrastructure.db.models import (
    accounts,
    allocation_plans,
    audit_log,
    ledger_entries,
    raw_transaction_revisions,
    raw_transactions,
)
from app.interfaces.telegram.audit import LoggedTelegram
from app.interfaces.telegram.plans import WaterfallUI
from app.interfaces.telegram.transport import FakeTelegram

pytestmark = pytest.mark.integration
START = date(2026, 12, 5)


async def test_baseline_uses_transaction_boundary_and_reverses_only_prestart_postings(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.transactions = [
        operation("nov-purchase", 8_000, day=date(2026, 11, 30)),
        operation("fund-purchase", 12_000, day=date(2026, 12, 4)),
        operation("same-day-before", 2_000, day=START),
        operation("same-day-posted-before", 3_000, day=START),
        operation("starter", 1_000_000, expense=None, income="gateway", day=START),
        operation("same-day-after", 4_000, day=START),
        operation("same-day-posted-after", 5_000, day=START),
    ]
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=1_650_050)
    gateway.accounts[1] = replace(gateway.accounts[1], balance_minor=-12_345)
    gateway.accounts[3] = replace(gateway.accounts[3], balance_minor=25_000, is_archived=True)
    await sync.sync(START)

    raw_ids = {tx.external_id: await tx_id(database, tx.external_id) for tx in gateway.transactions}
    async with database.transaction() as repo:
        for key, hour in (
            ("same-day-before", 7),
            ("same-day-posted-before", 8),
            ("starter", 9),
            ("same-day-after", 10),
            ("same-day-posted-after", 11),
        ):
            await repo.update(
                raw_transactions,
                raw_transactions.c.id == raw_ids[key],
                created_at=datetime(2026, 12, 5, hour, tzinfo=UTC),
            )

    review = ReviewService(database)
    for key, slug, amount in (
        ("nov-purchase", "groceries", 8_000),
        ("fund-purchase", "fund", 12_000),
        ("same-day-posted-before", "groceries", 3_000),
        ("same-day-posted-after", "groceries", 5_000),
    ):
        await review.confirm(raw_ids[key], {ids[slug]: amount}, idempotency_key=f"confirm:{key}")
    await review.confirm(
        raw_ids["same-day-posted-before"],
        {ids["cafes"]: 3_000},
        idempotency_key="reclassify:before",
    )

    async with database.transaction() as repo:
        before = {row["id"]: dict(row) for row in await repo.rows(ledger_entries)}
        raw_before = {row["id"]: row["raw_json"] for row in await repo.rows(raw_transactions)}
        revisions_before = [dict(row) for row in await repo.rows(raw_transaction_revisions)]
        assert await net_reimbursement(repo) == 12_000

    service = BaselineService(database)
    with pytest.raises(ValueError, match="поступление"):
        await service.apply(from_tx=raw_ids["same-day-before"])
    await asyncio.gather(*(service.apply(from_tx=raw_ids["starter"]) for _ in range(2)))

    async with database.transaction() as repo:
        account_rows = {row["zenmoney_account_id"]: row for row in await repo.rows(accounts)}
        assert account_rows["gateway"]["opening_balance_minor"] == 1_650_050
        assert account_rows["daily"]["opening_balance_minor"] == -12_345
        assert account_rows["savings"]["opening_balance_minor"] == 0
        assert account_rows["ignored"]["opening_balance_minor"] == 0
        assert account_rows["ignored"]["current_balance_minor"] == 25_000
        snapshots = await repo.rows(audit_log, audit_log.c.action == "baseline_snapshot")
        assert len(snapshots) == 1
        assert {
            row["account_id"]: (row["currency"], row["balance_minor"])
            for row in snapshots[0]["after_state"]["accounts"]
        } == {
            ids["gateway"]: ("RUB", 1_650_050),
            ids["daily"]: ("RUB", -12_345),
            ids["savings"]: ("RUB", 0),
        }
        ignored_events = await repo.rows(audit_log, audit_log.c.reason == "pre_baseline")
        assert any(row["entity_id"] == str(raw_ids["same-day-before"]) for row in ignored_events)

        raw = {row["id"]: row for row in await repo.rows(raw_transactions)}
        assert {key: row["raw_json"] for key, row in raw.items()} == raw_before
        assert raw[raw_ids["same-day-before"]]["review_status"] == "ignored"
        assert raw[raw_ids["same-day-after"]]["review_status"] == "pending_review"
        assert raw[raw_ids["starter"]]["review_status"] == "pending_review"
        assert raw[raw_ids["starter"]]["ingested_live"]
        assert [dict(row) for row in await repo.rows(raw_transaction_revisions)] == revisions_before

        entries = {row["id"]: dict(row) for row in await repo.rows(ledger_entries)}
        assert {key: entries[key] for key in before} == before
        prior_reversals = {row["reverses_entry_id"] for row in before.values()}
        reversals = [
            row
            for key, row in entries.items()
            if key not in before and row["entry_type"] == "reversal"
        ]
        assert {row["reverses_entry_id"] for row in reversals} == {
            key
            for key, row in before.items()
            if key not in prior_reversals
            and row["entry_type"] != "reversal"
            and row["raw_tx_id"] in (raw_ids["fund-purchase"], raw_ids["same-day-posted-before"])
        }
        assert len(reversals) == 3
        for row in reversals:
            original = before[row["reverses_entry_id"]]
            assert row["amount_minor"] == -original["amount_minor"]
            assert row["effective_date"] == original["effective_date"]
            assert row["raw_tx_id"] == original["raw_tx_id"]
        assert await net_reimbursement(repo) == 0
        assert (await state(repo, ids["fund"]))["spent_minor"] == 0
        assert (await state(repo, ids["cafes"]))["spent_minor"] == 0
        assert (await state(repo, ids["groceries"]))["spent_minor"] == 5_000
        assert (await state(repo, ids["groceries"], "2026-11"))["spent_minor"] == 8_000

    assert await review.confirm_income(
        raw_ids["starter"], idempotency_key="confirm:starter", require_pending=True
    )
    plan = await WaterfallService(database).propose(
        [raw_ids["starter"]], as_of=START, idempotency_key="first-waterfall"
    )
    assert plan

    await service.apply(from_tx=raw_ids["starter"])
    async with database.transaction() as repo:
        receipt = await repo.get(raw_transactions, id=raw_ids["starter"])
        assert receipt["review_status"] == "confirmed"
        assert len(await repo.rows(audit_log, audit_log.c.action == "baseline_snapshot")) == 1


async def test_date_baseline_preserves_every_operation_on_the_start_date(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.transactions = [
        operation("before-date", 2_000, day=date(2026, 12, 4)),
        operation("start-day-expense", 3_000, day=START),
        operation("start-day-income", 1_000_000, expense=None, income="gateway", day=START),
    ]
    await sync.backfill(START, START)
    await sync.sync(START)
    service = BaselineService(database)
    await service.apply(as_of=START)
    async with database.transaction() as repo:
        expense = await repo.get(raw_transactions, zenmoney_tx_id="start-day-expense")
        assert expense["review_status"] == "pending_review"

    review = ReviewService(database)
    await review.confirm(
        await tx_id(database, "start-day-expense"),
        {ids["groceries"]: 3_000},
        idempotency_key="expense-on-start",
    )
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=1_650_050)
    gateway.transactions[0] = operation(
        "before-date", 2_000, expense="gateway", day=date(2026, 12, 4)
    )
    gateway.transactions.append(operation("late-before-date", 4_000, day=date(2026, 12, 3)))
    gateway.transactions[1] = operation("start-day-expense", 3_000, day=date(2026, 12, 4))
    await sync.sync(START)
    await service.apply(as_of=START)
    with pytest.raises(ValueError):
        await service.apply(as_of=date(2026, 12, 4))
    with pytest.raises(ValueError):
        await ReviewService(database).confirm(
            await tx_id(database, "late-before-date"),
            {ids["groceries"]: 4_000},
            idempotency_key="pre-baseline-reclassify",
        )

    async with database.transaction() as repo:
        states = {
            row["zenmoney_tx_id"]: row["review_status"] for row in await repo.rows(raw_transactions)
        }
        assert states == {
            "before-date": "ignored",
            "late-before-date": "ignored",
            "start-day-expense": "ignored",
            "start-day-income": "pending_review",
        }
        incoming = await repo.get(raw_transactions, zenmoney_tx_id="start-day-income")
        assert incoming["ingested_live"]
        assert (await state(repo, ids["groceries"]))["spent_minor"] == 0
        gateway_row = await repo.get(accounts, zenmoney_account_id="gateway")
        assert gateway_row["opening_balance_minor"] == 650_050
        assert gateway_row["current_balance_minor"] == 1_650_050
        assert len(await repo.rows(audit_log, audit_log.c.action == "baseline_snapshot")) == 1


async def test_date_baseline_replaces_a_plan_proposed_for_start_day(database):
    gateway = Gateway()
    sync, _ = await configure(database, gateway)
    gateway.transactions = [
        operation("incoming", 1_000_000, expense=None, income="gateway", day=START)
    ]
    await sync.sync(START)
    receipt = await tx_id(database, "incoming")
    await ReviewService(database).confirm_income(receipt, idempotency_key="confirm:income")
    ui = WaterfallUI(
        database, LoggedTelegram(database, FakeTelegram()), sync=sync.sync, group_seconds=0
    )
    now = datetime.now(UTC) + timedelta(minutes=1)
    assert not await ui.propose_due(now)
    async with database.transaction() as repo:
        (original,) = await repo.rows(allocation_plans)

    await BaselineService(database).apply(as_of=START)

    assert not await ui.propose_due(now)
    async with database.transaction() as repo:
        assert (await repo.get(allocation_plans, id=original["id"]))["status"] == "superseded"
        (replacement,) = await repo.rows(allocation_plans, allocation_plans.c.status == "proposed")
        assert replacement["trigger_raw_tx_ids"] == [receipt]


async def test_baseline_refuses_to_unbalance_a_settled_reimbursement(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.transactions = [
        operation("fund-purchase", 12_000, day=date(2026, 12, 4)),
        operation("settlement", 12_000, expense="gateway", income="daily", day=START),
    ]
    await sync.sync(START)
    review = ReviewService(database)
    await review.confirm(
        await tx_id(database, "fund-purchase"),
        {ids["fund"]: 12_000},
        idempotency_key="fund-purchase",
    )
    assert (
        await review.confirm_reimbursement(
            await tx_id(database, "settlement"), idempotency_key="settlement"
        )
        == 12_000
    )

    with pytest.raises(ValueError, match="возмещение, которое пересекает"):
        await BaselineService(database).apply(as_of=START)

    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 0
        assert (await state(repo, ids["fund"]))["spent_minor"] == 12_000
        assert not await repo.rows(audit_log, audit_log.c.action == "baseline_snapshot")


async def test_cli_uses_a_fresh_sync_and_never_writes_baseline_when_sync_fails(
    database, monkeypatch
):
    gateway = Gateway()
    await configure(database, gateway)
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=1_750_050)
    gateway.transactions = [
        operation("incoming", 1_100_000, expense=None, income="gateway", day=START)
    ]
    gateway.break_pagination = True
    opened = []

    @asynccontextmanager
    async def fake_zenmoney_client():
        opened.append(gateway)
        yield gateway

    monkeypatch.setenv("DATABASE_URL", database.engine.url.render_as_string(hide_password=False))
    monkeypatch.setattr(cli, "open_tool_client", fake_zenmoney_client)
    monkeypatch.setattr(cli, "McpZenmoneyGateway", lambda client: client)
    args = Namespace(
        command="start-baseline", current_day=START, today=False, from_tx=None, as_of=START
    )

    with pytest.raises(RuntimeError, match="Provider unavailable"):
        await cli.run(args)

    async with database.transaction() as repo:
        account = await repo.get(accounts, zenmoney_account_id="gateway")
        assert account["opening_balance_minor"] == account["current_balance_minor"] == 650_050
        assert not await repo.rows(audit_log, audit_log.c.action == "baseline_snapshot")
        assert not await repo.get(raw_transactions, zenmoney_tx_id="incoming")

    gateway.break_pagination = False
    absent = gateway.accounts.pop()
    with pytest.raises(ValueError, match="не вернул все активные"):
        await cli.run(args)
    gateway.accounts.append(absent)
    result = await cli.run(args)
    assert len(opened) == 3
    assert gateway.requested[1] == START
    assert result["accounts"] == len(gateway.accounts)
    assert result["as_of"] == START.isoformat()
    assert not result["already_started"]

    async with database.transaction() as repo:
        account = await repo.get(accounts, zenmoney_account_id="gateway")
        assert account["opening_balance_minor"] == account["current_balance_minor"] == 1_750_050
        incoming = await repo.get(raw_transactions, zenmoney_tx_id="incoming")
        assert incoming["review_status"] == "pending_review" and incoming["ingested_live"]
