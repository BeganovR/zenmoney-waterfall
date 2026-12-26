from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import and_, func, or_, select

from app.application.baseline_service import baseline_boundary, pre_baseline_decision, read_baseline
from app.application.ledger_store import (
    account_roles,
    audit,
    ensure_states,
    existing_action,
    month_of,
    net_reimbursement,
    primary_accounts,
    write_postings,
)
from app.application.reimbursement_matches import (
    MATCH_WINDOW,
    observed_transfer_ids,
    recorded_reimbursements,
)
from app.application.review_queries import pending_review_operation
from app.application.review_service import (
    confirmed_deferred_expense,
    deferred_card_return,
    exact_card_return_expense,
    post_settlement,
    same_day_card_return_expense,
)
from app.application.waterfall_service import (
    _bank_order,
    _plan_transfer_matches,
    _reimbursement_in_flight,
    _transit_paths,
)
from app.domain.ledger import Posting
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    allocation_plans,
    audit_log,
    ledger_entries,
    raw_transactions,
)

VERIFICATION_DAYS = timedelta(days=14)
REMINDER_DELAY = timedelta(minutes=30)
APPLIED = ("applied", "modified_and_applied")
ALERT = "transfer_controller_alert"
HIDE = "hide_transfer_alert"
DISMISS = "dismiss_unexpected_transfer"
DEFER_REIMBURSEMENT = "defer_card_reimbursement"
ACCOUNT_ADJUSTMENT = "transfer_account_adjustment:"


@dataclass(frozen=True, slots=True)
class ControllerAlert:
    id: int
    kind: str
    plan_id: int | None
    tx_id: int | None
    origin: str
    destination: str
    expected_minor: int | None
    actual_minor: int | None
    day: date
    can_settle: bool = False
    pending_minor: int = 0
    direction: str | None = None


async def read_account_adjustments(repo) -> dict[int, int]:
    entries = ledger_entries.c
    result = await repo.session.execute(
        select(entries.note, func.sum(entries.amount_minor))
        .where(entries.note.startswith(ACCOUNT_ADJUSTMENT, autoescape=True))
        .group_by(entries.note)
    )
    return {int(note.removeprefix(ACCOUNT_ADJUSTMENT)): int(total) for note, total in result}


async def read_manual_account_buffer(repo, account_id: int) -> int:
    return int(
        await repo.session.scalar(
            select(func.coalesce(func.sum(ledger_entries.c.amount_minor), 0))
            .join(audit_log, ledger_entries.c.audit_log_id == audit_log.c.id)
            .where(
                ledger_entries.c.note == f"{ACCOUNT_ADJUSTMENT}{account_id}",
                audit_log.c.action == "reconcile_account_buffer",
            )
        )
    )


async def _event(repo, data, key):
    if previous := await existing_action(repo, key):
        return previous["id"]
    return await audit(
        repo,
        actor="system_sync",
        entity_type="allocation_plan" if data.get("plan_id") is not None else "raw_transaction",
        entity_id=data.get("plan_id") or data["tx_id"],
        action=ALERT,
        after=data,
        key=key,
    )


def _movement_plan(plan, movements):
    return {**plan, "transfer_summary": {**plan["transfer_summary"], "transfers": movements}}


def _valid(row):
    return (
        row["tx_type"] == "transfer"
        and not (row["is_hold"] or row["is_deleted"] or row["missing_in_latest_sync"])
        and row["outcome_minor"] == row["income_minor"] > 0
        and row["account_from_id"] != row["account_to_id"]
    )


async def _tracked_accounts(repo):
    return set(
        await repo.session.scalars(
            select(account_role_bindings.c.account_id)
            .join(accounts)
            .where(
                accounts.c.is_active,
                ~accounts.c.is_archived,
                accounts.c.currency == "RUB",
                account_role_bindings.c.role != "ignored",
            )
        )
    )


async def _unavailable(repo):
    settled, _ = await recorded_reimbursements(repo)
    return settled | await observed_transfer_ids(repo)


async def _record_match(repo, plan, index, movement, path, *, accepted=False):
    plan_id = plan["id"]
    terminal = path[-1]
    raw_ids = [row["id"] for row in path]
    expected = movement["amount_minor"]
    actual = terminal["income_minor"]
    audit_id = await audit(
        repo,
        actor="user" if accepted else "system_sync",
        entity_type="allocation_plan",
        entity_id=plan_id,
        action="accept_plan_transfer" if accepted else "verify_plan_transfer",
        after={
            "movement_index": index,
            "bank_transfer_raw_ids": raw_ids,
            "expected_minor": expected,
            "actual_minor": actual,
        },
        key=f"transfer-controller:resolution:{plan_id}:{index}",
    )
    delta = actual - expected
    reimbursement = movement.get("reimbursement_minor", 0)
    if reimbursement:
        pending = min(reimbursement, max(0, await net_reimbursement(repo)))
        await ensure_states(repo, [month_of(terminal["tx_date"])])
        settled = await post_settlement(
            repo,
            terminal,
            key=f"plan-reimbursement:{plan_id}",
            plan_id=plan_id,
            maximum_minor=reimbursement,
            planned_amount_minor=expected if delta else None,
            actor="user" if accepted else "system_sync",
        )
        if delta:
            # The remaining reimbursement is already reflected in expected account balances.
            delta += (
                (settled - pending) if movement.get("reimbursement_netted") else (pending - settled)
            )
    if delta:
        correction_day = terminal["tx_date"]
        await ensure_states(repo, [month_of(correction_day)])
        # Account-level corrections conserve money without changing envelope allocations.
        for account, amount in (
            (movement["account_from_id"], -delta),
            (movement["account_to_id"], delta),
        ):
            await write_postings(
                repo,
                (Posting("adjustment", amount, projection_entry_type="allocation"),),
                audit_id=audit_id,
                day=correction_day,
                note=f"{ACCOUNT_ADJUSTMENT}{account}",
                plan_id=plan_id,
                batch=str(account),
            )
    basis = dict(plan["basis"])
    verified = {**basis.get("verified_transfers", {}), str(index): raw_ids}
    alerts = dict(basis.get("verification_alerts", {}))
    alerts.pop(str(index), None)
    basis.update(
        verified_transfers=verified,
        verification_alerts=alerts,
        needs_transfer_verification=len(verified) < len(basis["expected_transfers"]),
    )
    (updated,) = await repo.update(allocation_plans, allocation_plans.c.id == plan_id, basis=basis)
    return updated


def _near_paths(match, rows, tracked, plan):
    rows = tuple(row for row in rows if row["created_at"] > plan["created_at"])
    terminal_amounts = {
        row["income_minor"]
        for row in rows
        if row["account_to_id"] == match.destination and row["income_minor"] != match.amount_minor
    }
    outgoing = defaultdict(list)
    for row in rows:
        outgoing[row["account_from_id"]].append(((*_bank_order(row), row["id"]), row))
        if (
            row["account_from_id"] == match.origin
            and row["account_to_id"] == match.destination
            and row["income_minor"] != match.amount_minor
        ):
            yield (row,)
    if not match.reimbursement_minor:
        for amount in sorted(terminal_amounts):
            yield from _transit_paths(
                replace(match, amount_minor=amount),
                outgoing,
                tracked,
                set(),
                allow_unordered_batch=True,
            )


async def _adopt_recent_forced_plans(repo, since, today) -> None:
    plans = allocation_plans.c
    events = audit_log.c
    result = await repo.session.execute(
        select(plans.id, events.after_state)
        .join(audit_log, events.entity_id == func.cast(plans.id, events.entity_id.type))
        .where(
            plans.status.in_(APPLIED),
            plans.applied_at >= since,
            ~plans.basis.has_key("expected_transfers"),  # noqa: W601
            events.entity_type == "allocation_plan",
            events.action == "apply_plan",
            events.after_state["force_applied"].as_boolean().is_(True),
        )
    )
    for plan_id, previous in result:
        plan = await repo.get(allocation_plans, id=plan_id)
        basis = plan["basis"]
        summary = plan["transfer_summary"]
        already_recorded = set(previous.get("bank_transfer_raw_ids", ())) - {
            int(raw_id) for raw_id in basis.get("funding", {}).get("transfers", {})
        }
        matches = await _plan_transfer_matches(
            repo,
            plan,
            date.fromisoformat(summary["as_of"]),
            through=today,
            recorded_ids=already_recorded,
            allow_unordered_batch=True,
        )
        await repo.update(
            allocation_plans,
            plans.id == plan_id,
            basis={
                **basis,
                "expected_transfers": summary["transfers"],
                "needs_transfer_verification": any(not match.matched for match in matches),
                "verified_transfers": {
                    str(index): [row["id"] for row in match.candidates]
                    for index, match in enumerate(matches)
                    if match.matched
                },
            },
        )


async def scan_transfers(repo, today, *, now=None) -> set[int]:
    now = now or datetime.now(UTC)
    await _adopt_recent_forced_plans(repo, now - VERIFICATION_DAYS, today)
    plans = await repo.rows(
        allocation_plans,
        (
            (allocation_plans.c.status.in_(APPLIED))
            & allocation_plans.c.basis["needs_transfer_verification"].as_boolean().is_(True)
            & (allocation_plans.c.applied_at >= now - VERIFICATION_DAYS)
        )
        | (
            (allocation_plans.c.status == "proposed")
            & (
                allocation_plans.c.transfer_summary["as_of"].astext
                >= (today - MATCH_WINDOW).isoformat()
            )
        ),
        order_by=(allocation_plans.c.created_at, allocation_plans.c.id),
    )
    if not plans:
        return set()
    unavailable = await _unavailable(repo)
    tracked = await _tracked_accounts(repo)
    raw = raw_transactions.c
    rows = [
        row
        for row in await repo.rows(
            raw_transactions,
            raw.tx_type == "transfer",
            raw.tx_date.between(today - MATCH_WINDOW - VERIFICATION_DAYS, today),
            raw.account_from_id.in_(tracked),
            raw.account_to_id.in_(tracked),
            raw.id.not_in(unavailable),
        )
        if _valid(row)
    ]
    exact_claims = Counter()
    protected = set()
    checks = {}
    for plan in plans:
        basis = plan["basis"]
        pending = [
            (index, movement)
            for index, movement in enumerate(
                basis.get("expected_transfers", plan["transfer_summary"]["transfers"])
            )
            if str(index) not in basis.get("verified_transfers", {})
        ]
        day = date.fromisoformat(plan["transfer_summary"]["as_of"])
        matches = await _plan_transfer_matches(
            repo,
            _movement_plan(plan, [item for _, item in pending]),
            day,
            through=today,
            allow_unordered_batch=True,
        )
        for match in matches:
            if plan["status"] in APPLIED:
                exact_claims.update(row["id"] for row in match.candidates)
            protected.update(row["id"] for row in match.candidates)
        checks[plan["id"]] = (pending, matches, day)

    near_checks = {}
    near_claims = Counter()
    for plan in plans:
        pending, matches, day = checks[plan["id"]]
        candidates = [
            row
            for row in rows
            if day <= row["tx_date"] <= day + MATCH_WINDOW
            and row["id"] not in protected
            and str(row["id"]) not in plan["basis"].get("funding", {}).get("transfers", {})
        ]
        for (index, _), match in zip(pending, matches, strict=True):
            if match.candidates or match.ambiguous:
                continue
            paths = list(_near_paths(match, candidates, tracked, plan))
            if len(paths) == 1:
                near_checks[plan["id"], index] = paths[0]
                if plan["status"] in APPLIED:
                    near_claims.update(row["id"] for row in paths[0])
    protected.update(row["id"] for path in near_checks.values() for row in path)

    for plan in plans:
        if plan["status"] not in APPLIED:
            continue
        pending, matches, day = checks[plan["id"]]
        active = {}
        for (index, movement), match in zip(pending, matches, strict=True):
            if match.matched and all(exact_claims[row["id"]] == 1 for row in match.candidates):
                plan = await _record_match(repo, plan, index, movement, match.candidates)
                continue
            data = {
                "plan_id": plan["id"],
                "index": index,
                "origin_id": match.origin,
                "destination_id": match.destination,
                "expected_minor": match.amount_minor,
                "day": day.isoformat(),
            }
            path = near_checks.get((plan["id"], index), ())
            key = f"transfer-controller:{plan['id']}:{index}"
            if path and all(near_claims[row["id"]] == 1 for row in path):
                terminal = path[-1]
                ids = [row["id"] for row in path]
                actual = terminal["income_minor"]
                active[str(index)] = await _event(
                    repo,
                    dict(
                        data,
                        kind="mismatch",
                        tx_id=terminal["id"],
                        raw_ids=ids,
                        actual_minor=actual,
                    ),
                    f"{key}:mismatch:{terminal['id']}:{actual}",
                )
            elif now >= plan["applied_at"] + REMINDER_DELAY:
                active[str(index)] = await _event(
                    repo, dict(data, kind="missing"), f"{key}:missing"
                )
        if active != plan["basis"].get("verification_alerts", {}):
            await repo.update(
                allocation_plans,
                allocation_plans.c.id == plan["id"],
                basis={**plan["basis"], "verification_alerts": active},
            )
    return protected


async def record_unexpected_transfers(repo, raw_ids, protected) -> None:
    if not raw_ids:
        return
    tracked = await _tracked_accounts(repo)
    blocked = protected | await _unavailable(repo)
    baseline = await read_baseline(repo)
    boundary = baseline_boundary(baseline) if baseline else None
    raw = raw_transactions.c
    for row in await repo.rows(
        raw_transactions,
        raw.id.in_(raw_ids),
        raw.id.not_in(blocked),
        raw.ingested_live,
        raw.tx_type == "transfer",
        raw.account_from_id.in_(tracked),
        raw.account_to_id.in_(tracked),
    ):
        if _valid(row) and not (boundary and boundary.excludes(row)):
            await _event(
                repo,
                {
                    "kind": "unexpected",
                    "tx_id": row["id"],
                    "origin_id": row["account_from_id"],
                    "destination_id": row["account_to_id"],
                    "day": row["tx_date"].isoformat(),
                },
                f"transfer-controller:unexpected:{row['id']}",
            )


async def _unexpected_row(repo, data, protected):
    row = await repo.get(raw_transactions, id=data["tx_id"])
    if (
        row is None
        or not _valid(row)
        or row["id"] in protected
        or row["account_from_id"] != data["origin_id"]
        or row["account_to_id"] != data["destination_id"]
    ):
        return None
    return row


async def _settlement_direction(repo, row, pending):
    origin = await account_roles(repo, row["account_from_id"])
    target = await account_roles(repo, row["account_to_id"])
    gateway_roles = {"gateway", "sinking_funds"}
    if pending > 0 and origin & gateway_roles and "daily_card" in target:
        return "gateway_to_card"
    if pending < 0 and "daily_card" in origin and target & gateway_roles:
        return "card_to_gateway"
    return None


async def _pending_matching_expenses(repo, transfer):
    raw = raw_transactions.c
    return tuple(
        await repo.session.scalars(
            select(raw.id).where(
                pending_review_operation(),
                raw.account_from_id == transfer["account_to_id"],
                raw.outcome_minor == transfer["income_minor"],
                raw.tx_type.in_(("expense", "transfer")),
                raw.tx_date.between(transfer["tx_date"] - MATCH_WINDOW, transfer["tx_date"]),
                ~raw.missing_in_latest_sync,
            )
        )
    )


async def auto_settle_card_returns(repo, today, protected) -> None:
    """Run while the sync lock is held, after the plan matcher has reserved bank transfers."""
    tracked = await _tracked_accounts(repo)
    bindings = await repo.rows(
        account_role_bindings,
        account_role_bindings.c.account_id.in_(tracked),
        account_role_bindings.c.role.in_(("gateway", "sinking_funds", "daily_card")),
    )
    origins = {item["account_id"] for item in bindings if item["role"] != "daily_card"}
    cards = {item["account_id"] for item in bindings if item["role"] == "daily_card"}
    if not origins or not cards:
        return
    raw = raw_transactions.c
    unavailable = protected | await _unavailable(repo)
    dismissed = await repo.rows(audit_log, audit_log.c.action == DISMISS)
    unavailable.update(int(event["entity_id"]) for event in dismissed)
    baseline = await read_baseline(repo)
    boundary = baseline_boundary(baseline) if baseline else None
    rows = await repo.rows(
        raw_transactions,
        raw.id.not_in(unavailable),
        raw.ingested_live,
        raw.review_status == "ignored",
        raw.tx_type == "transfer",
        raw.tx_date.between(today - MATCH_WINDOW + timedelta(days=1), today),
        or_(
            and_(raw.account_from_id.in_(origins), raw.account_to_id.in_(cards)),
            and_(raw.account_from_id.in_(cards), raw.account_to_id.in_(origins)),
        ),
        ~pre_baseline_decision(raw.id),
        order_by=(raw.tx_date, raw.id),
    )
    rows = [row for row in rows if _valid(row) and not (boundary and boundary.excludes(row))]
    reversed_rows = [
        row
        for row in rows
        if row["account_from_id"] in cards - origins and row["account_to_id"] in origins - cards
    ]
    rows = [
        row for row in rows if row["account_from_id"] in origins and row["account_to_id"] in cards
    ]
    repetitions = Counter((row["account_to_id"], row["income_minor"]) for row in rows)
    pending = await net_reimbursement(repo)
    in_flight = await _reimbursement_in_flight(repo, today) if pending > 0 else 0
    entries = ledger_entries.c
    effect = func.coalesce(entries.projection_entry_type, entries.entry_type)
    if pending < 0:
        roles = await primary_accounts(repo)
        targets = {roles.get("gateway"), roles.get("sinking_funds")}
        matches = [
            row
            for row in reversed_rows
            if row["account_from_id"] == roles.get("daily_card")
            and row["account_to_id"] in targets
            and row["income_minor"] == row["outcome_minor"] > 0
        ]
        counts = Counter(row["income_minor"] for row in matches)
        for row in matches:
            amount = row["income_minor"]
            if counts[amount] != 1 or amount > -pending:
                continue
            historical_net = await repo.session.scalar(
                select(func.coalesce(func.sum(entries.amount_minor), 0)).where(
                    effect.in_(("reimbursement_accrued", "reimbursement_settled")),
                    entries.effective_date <= row["tx_date"],
                )
            )
            if historical_net <= -amount:
                await ensure_states(repo, [month_of(row["tx_date"])])
                pending += await post_settlement(
                    repo,
                    row,
                    key=f"transfer-controller:reverse-settle:{row['id']}",
                    actor="system_sync",
                )
    for row in rows:
        amount = row["income_minor"]
        deferred_key = f"transfer-controller:defer:{row['id']}:{amount}:{row['account_to_id']}"
        deferred = await deferred_card_return(repo, row)
        pending_ids = await _pending_matching_expenses(repo, row)
        if pending_ids:
            if deferred is None:
                await audit(
                    repo,
                    actor="system_sync",
                    entity_type="raw_transaction",
                    entity_id=row["id"],
                    action=DEFER_REIMBURSEMENT,
                    after={"expense_ids": list(pending_ids)},
                    key=deferred_key,
                )
            continue
        if repetitions[row["account_to_id"], amount] != 1:
            continue
        matched_expense = None
        if deferred:
            expense = await confirmed_deferred_expense(repo, row, deferred)
            if expense is None or expense["is_hold"]:
                continue
            matched_expense = expense["id"]
        else:
            if in_flight:
                continue
            expense = await same_day_card_return_expense(repo, row)
            if expense is not None:
                if expense["is_hold"]:
                    await audit(
                        repo,
                        actor="system_sync",
                        entity_type="raw_transaction",
                        entity_id=row["id"],
                        action=DEFER_REIMBURSEMENT,
                        after={"expense_ids": [expense["id"]]},
                        key=deferred_key,
                    )
                    continue
                if await exact_card_return_expense(repo, row) is None:
                    continue
                matched_expense = expense["id"]
            elif amount != pending or amount > await repo.session.scalar(
                select(func.coalesce(func.sum(entries.amount_minor), 0)).where(
                    effect.in_(("reimbursement_accrued", "reimbursement_settled")),
                    entries.effective_date <= row["tx_date"],
                )
            ):
                continue
        await ensure_states(repo, [month_of(row["tx_date"])])
        pending -= await post_settlement(
            repo,
            row,
            key=f"transfer-controller:auto-settle:{row['id']}",
            actor="system_sync",
            expense_raw_tx_id=matched_expense,
            exact_expense_match=matched_expense is not None,
        )


class TransferController:
    def __init__(self, db):
        self.db = db

    async def verify(self, today):
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            protected = await scan_transfers(repo, today)
            await auto_settle_card_returns(repo, today, protected)
            return protected

    async def alerts(self, today) -> tuple[ControllerAlert, ...]:
        async with self.db.transaction() as repo:
            plans = await repo.rows(
                allocation_plans,
                allocation_plans.c.status.in_(APPLIED),
                allocation_plans.c.basis["needs_transfer_verification"].as_boolean().is_(True),
                allocation_plans.c.applied_at >= datetime.now(UTC) - VERIFICATION_DAYS,
            )
            pending_ids = {
                event_id
                for plan in plans
                for event_id in plan["basis"].get("verification_alerts", {}).values()
            }
            data_col = audit_log.c.after_state
            events = await repo.rows(
                audit_log,
                audit_log.c.action == ALERT,
                or_(
                    audit_log.c.id.in_(pending_ids),
                    (data_col["kind"].astext == "unexpected")
                    & data_col["day"].astext.between(
                        (today - MATCH_WINDOW).isoformat(), today.isoformat()
                    ),
                ),
                order_by=(audit_log.c.id,),
            )
            if not events:
                return ()
            unexpected_ids = {
                str(event["after_state"]["tx_id"])
                for event in events
                if event["after_state"]["kind"] == "unexpected"
            }
            dismissed = {
                int(event["entity_id"])
                for event in await repo.rows(
                    audit_log,
                    audit_log.c.action.in_((DISMISS, HIDE)),
                    audit_log.c.entity_id.in_(unexpected_ids),
                )
            }
            unavailable = dismissed | await _unavailable(repo) if unexpected_ids else set()
            names = {row["id"]: row["title"] for row in await repo.rows(accounts)}
            pending = await net_reimbursement(repo) if unexpected_ids else 0
            result = []
            for event in events:
                data = event["after_state"]
                day = date.fromisoformat(data["day"])
                actual = data.get("actual_minor")
                direction = None
                if data["kind"] == "unexpected":
                    if not today - MATCH_WINDOW <= day <= today:
                        continue
                    row = await _unexpected_row(repo, data, unavailable)
                    if row is None:
                        continue
                    actual = row["income_minor"]
                    direction = await _settlement_direction(repo, row, pending)
                    if await _settlement_direction(repo, row, 1):
                        if await _pending_matching_expenses(repo, row):
                            continue
                        deferred = await deferred_card_return(repo, row)
                        if deferred:
                            expense = await confirmed_deferred_expense(repo, row, deferred)
                            if expense and expense["is_hold"]:
                                continue
                elif event["id"] not in pending_ids:
                    continue
                result.append(
                    ControllerAlert(
                        event["id"],
                        data["kind"],
                        data.get("plan_id"),
                        data.get("tx_id"),
                        names.get(data["origin_id"], "Счёт"),
                        names.get(data["destination_id"], "Счёт"),
                        data.get("expected_minor"),
                        actual,
                        day,
                        direction is not None,
                        abs(pending) if direction else 0,
                        direction,
                    )
                )
            return tuple(result)

    async def accept(self, alert_id, today):
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            await scan_transfers(repo, today)
            event = await repo.get(audit_log, id=alert_id)
            if (
                event is None
                or event["action"] != ALERT
                or event["after_state"]["kind"] != "mismatch"
            ):
                raise ValueError("Расхождение уже закрыто или недоступно")
            data = event["after_state"]
            plan = await repo.get(allocation_plans, id=data["plan_id"])
            index = data["index"]
            if (
                plan is None
                or plan["status"] not in APPLIED
                or plan["applied_at"] < datetime.now(UTC) - VERIFICATION_DAYS
                or plan["basis"].get("verification_alerts", {}).get(str(index)) != alert_id
            ):
                raise ValueError("Расхождение изменилось или уже закрыто")
            path = [await repo.get(raw_transactions, id=raw_id) for raw_id in data["raw_ids"]]
            if any(row is None or not _valid(row) for row in path):
                raise ValueError("Перевод изменился. Выполните сверку снова")
            await _record_match(
                repo, plan, index, plan["basis"]["expected_transfers"][index], path, accepted=True
            )

    async def settle(self, alert_id, today):
        return await self._resolve_unexpected(alert_id, today, settle=True)

    async def dismiss(self, alert_id, today):
        return await self._resolve_unexpected(alert_id, today, settle=False)

    async def hide(self, alert_id, today):
        return await self._resolve_unexpected(alert_id, today, settle=False, hide=True)

    async def _resolve_unexpected(self, alert_id, today, *, settle, hide=False):
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            protected = await scan_transfers(repo, today)
            event = await repo.get(audit_log, id=alert_id)
            if (
                event is None
                or event["action"] != ALERT
                or event["after_state"]["kind"] != "unexpected"
            ):
                raise ValueError("Уведомление о переводе недоступно")
            data = event["after_state"]
            intent = "hide" if hide else "dismiss"
            key = f"transfer-controller:{intent}:{data['tx_id']}"
            if await existing_action(repo, key):
                return
            row = await _unexpected_row(repo, data, protected | await _unavailable(repo))
            if row is None:
                raise ValueError("Перевод изменился или уже учтён")
            if settle:
                if not await _settlement_direction(repo, row, await net_reimbursement(repo)):
                    raise ValueError("Для этого перевода нет возмещения, которое можно зачесть")
                await ensure_states(repo, [month_of(row["tx_date"])])
                return await post_settlement(
                    repo, row, key=f"transfer-controller:settle:{row['id']}"
                )
            await audit(
                repo,
                actor="user",
                entity_type="raw_transaction",
                entity_id=row["id"],
                action=HIDE if hide else DISMISS,
                after={"alert_id": alert_id},
                key=key,
            )
