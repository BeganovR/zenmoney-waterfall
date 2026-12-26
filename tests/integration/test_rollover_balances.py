from datetime import date

import pytest
from test_application_services import Gateway, configure

from app.application.budget_service import BudgetReadService
from app.application.dashboard_service import DashboardService
from app.application.ledger_store import audit, ensure_states, write_postings
from app.application.month_close_service import MonthCloseService
from app.application.waterfall_service import read_cashflow_snapshot
from app.domain.ledger import Posting
from app.infrastructure.db.models import envelopes

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("control", "fixed", "budget", "spent"),
    [
        ("strict_weekly", None, 19_400, 6_000),
        ("monthly_soft_weekly", None, 19_400, 6_000),
        ("strict_weekly_fixed", 10_000, 10_000, 8_000),
    ],
)
async def test_dashboard_reads_actual_weekly_spending_and_limit(
    database, control, fixed, budget, spent
):
    _, ids = await configure(database, Gateway())
    yesterday, today = date(2026, 11, 30), date(2026, 12, 1)
    async with database.transaction() as repo:
        await repo.lock_sync()
        await repo.update(
            envelopes,
            envelopes.c.id == ids["groceries"],
            control_mode=control,
            weekly_fixed_minor=fixed,
        )
        await ensure_states(repo, ("2026-11", "2026-12"))
        audit_id = await audit(
            repo, actor="user", entity_type="budget_period", entity_id="2026-12", action="fund_test"
        )
        for day, postings in (
            (yesterday, (Posting("expense", 2_000, ids["groceries"]),)),
            (
                today,
                (
                    Posting("expense", 7_000, ids["groceries"]),
                    Posting("refund", -1_000, ids["groceries"]),
                ),
            ),
        ):
            await write_postings(repo, postings, audit_id=audit_id, day=day, batch=day.isoformat())

    daily = {item.slug: item for item in (await DashboardService(database).read(today)).daily}
    assert (daily["groceries"].week_budget_minor, daily["groceries"].week_spent_minor) == (
        budget,
        spent,
    )
    assert daily["groceries"].spent_minor == 6_000
    assert daily["cafes"].week_budget_minor is None
    assert daily["cafes"].week_spent_minor is None


async def test_open_rollover_balances_are_visible_and_stay_earmarked_at_month_boundary(database):
    _, ids = await configure(database, Gateway())
    november = date(2026, 11, 28)
    december = date(2026, 12, 29)
    january = date(2027, 1, 1)

    async with database.transaction() as repo:
        await repo.lock_sync()
        await repo.update(envelopes, envelopes.c.id == ids["mandatory"], rollover=True)
        await ensure_states(repo, ("2026-11", "2026-12"))
        audit_id = await audit(
            repo, actor="user", entity_type="budget_period", entity_id="2026-12", action="fund_test"
        )
        for day, postings in (
            (
                november,
                (
                    Posting("allocation", 8_000, ids["fund"]),
                    Posting("expense", 10_000, ids["fund"]),
                    Posting("allocation", 5_000, ids["mandatory"]),
                ),
            ),
            (
                december,
                (
                    Posting("allocation", 27_000, ids["fund"]),
                    Posting("expense", 6_000, ids["fund"]),
                    Posting("allocation", 7_000, ids["mandatory"]),
                    Posting("allocation", 4_000, ids["groceries"]),
                ),
            ),
        ):
            await write_postings(repo, postings, audit_id=audit_id, day=day, batch=day.isoformat())

    budget = BudgetReadService(database, today=lambda: january)
    dashboard = DashboardService(database)
    first_view = await dashboard.read(january)
    assert first_view.funds_minor == 19_000
    assert first_view.gateway_minor == 650_050
    async with database.transaction() as repo:
        snapshot = await read_cashflow_snapshot(repo, january)
        assert snapshot.gateway_free_minor == 650_050 - 19_000 - 12_000
        await repo.lock_sync()
        await ensure_states(repo, ("2027-01",))
        audit_id = await audit(
            repo, actor="user", entity_type="budget_period", entity_id="2027-01", action="fund_test"
        )
        await write_postings(
            repo,
            (
                Posting("allocation", 8_000, ids["fund"]),
                Posting("expense", 4_000, ids["fund"]),
                Posting("allocation", 1_000, ids["mandatory"]),
            ),
            audit_id=audit_id,
            day=january,
        )

    async def verify() -> None:
        expected = {"fund": (23_000, 8_000, 4_000), "mandatory": (13_000, 1_000, 0)}
        for data in (await budget.plan(), await budget.snapshot("2027-01")):
            by_slug = {envelope["slug"]: envelope for envelope in data["envelopes"]}
            for slug, amounts in expected.items():
                assert (
                    tuple(
                        by_slug[slug][key]
                        for key in ("available_minor", "allocated_minor", "spent_minor")
                    )
                    == amounts
                )
            assert by_slug["groceries"]["available_minor"] == 0
        assert (await dashboard.read(january)).funds_minor == 23_000
        async with database.transaction() as repo:
            snapshot = await read_cashflow_snapshot(repo, january)
            assert snapshot.gateway_free_minor == 650_050 - 23_000 - 13_000

    await verify()
    service = MonthCloseService(database)
    await service.close("2026-11", as_of=january, idempotency_key="close-nov")
    await verify()
    await service.close("2026-12", as_of=january, idempotency_key="close-dec")
    await verify()


@pytest.mark.parametrize("slug", ["mandatory", "groceries"])
async def test_opening_balance_already_covers_previous_deficit(database, slug):
    _, ids = await configure(database, Gateway())
    today = date(2026, 12, 18)
    async with database.transaction() as repo:
        await repo.lock_sync()
        await ensure_states(repo, ("2026-12",))
        for action, amount in (("close_month", -8000), ("reconcile_closed_month", -1500)):
            record = await audit(
                repo, actor="user", entity_type="budget_period", entity_id="2026-11", action=action
            )
            await write_postings(
                repo,
                [
                    Posting(
                        "adjustment",
                        amount,
                        ids[slug],
                        "2026-12",
                        projection_entry_type="rollover_in",
                    )
                ],
                audit_id=record,
                day=today.replace(day=1),
            )
            if action == "close_month":
                await audit(
                    repo,
                    actor="user",
                    entity_type="budget_baseline",
                    entity_id="2026-12",
                    action="baseline_snapshot",
                    after={"as_of": "2026-12-03"},
                    key="budget:start-baseline",
                )
        snapshot = await read_cashflow_snapshot(repo, today)
        state = next(
            s for s in snapshot.states if s.envelope_id == ids[slug] and s.year_month == "2026-12"
        )
        assert state.rollover_minor == -1500


async def test_next_month_card_reserve_is_backed_but_not_spendable_today(database):
    _, ids = await configure(database, Gateway())
    today = date(2026, 12, 20)
    async with database.transaction() as repo:
        await repo.lock_sync()
        await ensure_states(repo, ("2026-12", "2027-01"))
        record = await audit(
            repo, actor="user", entity_type="budget_period", entity_id="2026-12", action="fund_test"
        )
        await write_postings(
            repo,
            [Posting("allocation", 12345, ids["groceries"], "2027-01")],
            audit_id=record,
            day=today,
        )
    plan = await BudgetReadService(database, lambda: today).plan()
    row = next(e for e in plan["envelopes"] if e["id"] == ids["groceries"])
    assert row["available_minor"] == 0
    assert any(
        (a.get("balance_audit") or {}).get("components_minor", {}).get("daily") == 12345
        for a in plan["accounts"]
    )
