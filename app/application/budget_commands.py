from collections import defaultdict
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from uuid import uuid4

from sqlalchemy import func, select

from app.application.budget_service import audit_account_balances, budget_version, timeline_response
from app.application.ledger_store import (
    audit,
    ensure_states,
    existing_action,
    goal_posting_totals,
    primary_accounts,
    read_prior_rollover_balances,
    read_states,
    write_postings,
)
from app.application.review_service import classify_confirmed, load_raw, post_settlement
from app.application.scheduled_expenses import expense_release_postings
from app.application.transfer_controller import ACCOUNT_ADJUSTMENT
from app.domain.ledger import Posting
from app.domain.weekly import DAY, month_key
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    allocation_plan_items,
    allocation_plans,
    audit_log,
    budget_periods,
    envelope_period_state,
    envelopes,
    merchant_rules,
    one_off_goals,
    raw_transactions,
    timeline_overrides,
)
from app.worker import REVIEW_PREDICTIONS_CHANNEL

PRIMARY_ROLES = {"gateway", "daily_card", "sinking_funds", "savings"}


class BudgetNotFound(ValueError):
    pass


class BudgetConflict(ValueError):
    pass


@dataclass(slots=True)
class CommandReplay:
    replayed: bool = False
    amount_minor: int | None = None


def _state(row, keys):
    return {key: row[key] for key in keys}


async def _get(repo, table, entity_id):
    row = await repo.get(table, id=entity_id)
    if row is None:
        raise BudgetNotFound("Запись не найдена")
    return row


async def _record_change(repo, entity_type, entity_id, before, after, *, action="update"):
    if before != after:
        await audit(
            repo,
            actor="user",
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            before=before,
            after=after,
        )


async def _duplicate_create(repo, key, action, payload):
    if not key:
        return None
    result = await existing_action(repo, key)
    if result:
        if result["action"] != action or result["after_state"] != payload:
            raise BudgetConflict("Ключ уже использован для другого запроса")
        return result["entity_id"]
    return None


def _expense_date(today: date, scheduled_date: date) -> None:
    if not today <= scheduled_date <= today + 45 * DAY:
        raise ValueError("Выберите дату в ближайшие 45 дней")


def _expense_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= 150 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("Укажите название расхода")
    return name


async def create_scheduled_expense(
    repo, today, name, scheduled_date, amount_minor, *, key=None
) -> str:
    _expense_date(today, scheduled_date)
    name = _expense_name(name)
    if type(amount_minor) is not int or not 1 <= amount_minor <= 10**14:
        raise ValueError("Укажите положительную сумму расхода")
    payload = {"name": name, "date": scheduled_date.isoformat(), "amount_minor": amount_minor}
    if duplicate := await _duplicate_create(repo, key, "create_expense", payload):
        return duplicate
    event_id = f"expense:{uuid4()}"
    await repo.insert(
        timeline_overrides,
        event_key=event_id,
        kind="expense",
        title=name,
        scheduled_date=scheduled_date,
        amount_minor=amount_minor,
    )
    await audit(
        repo,
        actor="user",
        entity_type="timeline_event",
        entity_id=event_id,
        action="create_expense",
        after=payload,
        key=key,
    )
    return event_id


def _expense_state(row):
    return {
        "event_key": row["event_key"],
        "name": row["title"],
        "date": row["scheduled_date"].isoformat(),
        "amount_minor": row["amount_minor"],
        "is_paid": row["is_paid"],
    }


async def _expense_change(repo, today, existing, after, *, action, keep_minor=0):
    before = _expense_state(existing)
    key = existing["event_key"]
    postings = await expense_release_postings(repo, key, keep_minor=keep_minor)
    audit_id = await audit(
        repo,
        actor="user",
        entity_type="timeline_event",
        entity_id=key,
        action=action,
        before=before,
        after={**after, "released_minor": -sum(item.amount_minor for item in postings)},
    )
    await write_postings(repo, postings, audit_id=audit_id, day=today)


async def _move_goal_reserve(repo, day, goal_id, fund_id, amount):
    month = month_key(day)
    period = await repo.get(budget_periods, year_month=month)
    if period and period["status"] != "open":
        raise BudgetConflict("Месяц уже закрыт")
    await ensure_states(repo, [month])
    fund = await _get(repo, envelopes, fund_id)
    if (
        fund["layer"] != "sinking_fund"
        or fund["account_role"] != "sinking_funds"
        or not fund["is_active"]
    ):
        raise BudgetConflict("Выберите действующий накопительный фонд")
    goal = await _get(repo, one_off_goals, goal_id)
    funded, _ = (await goal_posting_totals(repo, goal_id)).get(goal_id, (0, 0))
    if amount > 0:
        available = (await read_prior_rollover_balances(repo, month)).get(fund_id, 0)
        available += sum(
            state.available_minor
            for state in await read_states(repo, [month])
            if state.envelope_id == fund_id
        )
        if amount > available:
            raise BudgetConflict("В фонде недостаточно денег")
        if amount + funded > goal["target_amount_minor"]:
            raise BudgetConflict("Сумма больше остатка до цели")
    action = "fund_goal_from_reserve" if amount > 0 else "return_goal_to_fund"
    event = await audit(
        repo,
        actor="user",
        entity_type="one_off_goal",
        entity_id=goal_id,
        action=action,
        after={"fund_id": fund_id, "amount_minor": amount, "year_month": month},
    )
    # A transfer of existing reserves must not reopen the monthly contribution.
    await write_postings(
        repo,
        (
            Posting(
                "adjustment",
                -amount,
                envelope_id=fund_id,
                projection_entry_type="rollover_out" if amount > 0 else "rollover_in",
            ),
            Posting("adjustment", amount, goal_id=goal_id, projection_entry_type="allocation"),
        ),
        audit_id=event,
        day=day,
        note=action,
    )
    if amount > 0 and funded + amount == goal["target_amount_minor"]:
        await repo.update(one_off_goals, one_off_goals.c.id == goal_id, status="funded")


async def _return_unused_goal_funds(repo, day, goal_id):
    funded, spent = (await goal_posting_totals(repo, goal_id)).get(goal_id, (0, 0))
    left = max(0, funded - spent)
    if not left:
        return
    for event in await repo.rows(
        audit_log,
        audit_log.c.entity_type == "one_off_goal",
        audit_log.c.entity_id == str(goal_id),
        audit_log.c.action == "fund_goal_from_reserve",
        order_by=(audit_log.c.id.desc(),),
    ):
        data = event["after_state"]
        refund = min(left, data["amount_minor"])
        await _move_goal_reserve(repo, day, goal_id, data["fund_id"], -refund)
        left -= refund
        if not left:
            break
    if left:
        await audit(
            repo,
            actor="waterfall_engine",
            entity_type="one_off_goal",
            entity_id=goal_id,
            action="release_unused_goal",
            after={"amount_minor": left, "year_month": month_key(day)},
        )


class BudgetCommands:
    def __init__(self, db, today: Callable[[], date], *, expected_version: str | None = None):
        self.expected_version = expected_version
        self.db = db
        self.today = today

    @asynccontextmanager
    async def _command(self, key: str | None, action: str, payload: dict):
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            marker = f"webapp:command:{key}" if key else None
            existing = await existing_action(repo, marker) if marker else None
            state = existing["after_state"] if existing else None
            if state is not None and (state["action"], state["payload"]) != (action, payload):
                raise BudgetConflict("Ключ уже использован для другого запроса")
            if (
                state is None
                and self.expected_version is not None
                and self.expected_version != await budget_version(repo, self.today())
            ):
                raise BudgetConflict(
                    "Бюджет изменился. Ничего не сохранено. Закройте форму и откройте её заново."
                )
            replay = CommandReplay(state is not None, state and state.get("amount_minor"))
            yield repo, replay
            if marker and not replay.replayed:
                await audit(
                    repo,
                    actor="user",
                    entity_type="webapp_command",
                    entity_id=action,
                    action="request_completed",
                    after={
                        "action": action,
                        "payload": payload,
                        "amount_minor": replay.amount_minor,
                    },
                    key=marker,
                )

    async def edit_event(
        self, key: str, *, scheduled_date: date | None = None, request_key: str | None = None
    ) -> dict:
        today = self.today()
        action = "mark_paid" if scheduled_date is None else "reschedule"
        payload = {"event": key, "date": scheduled_date.isoformat() if scheduled_date else None}
        async with self._command(request_key, action, payload) as (repo, replay):
            if (
                not replay.replayed
                and scheduled_date is not None
                and not today <= scheduled_date <= today + 365 * DAY
            ):
                raise ValueError("Дата должна быть в пределах ближайшего года")
            result = await timeline_response(repo, today, 45)
            if replay.replayed:
                return result
            event = next(
                (
                    event
                    for window in result["windows"]
                    for event in window["events"]
                    if event["id"] == key
                ),
                None,
            )
            existing = await repo.get(timeline_overrides, event_key=key)
            if event is None and existing is None:
                raise BudgetNotFound("Событие не найдено")
            if (event and event["paid"]) or (existing and existing["is_paid"]):
                if scheduled_date is not None:
                    raise BudgetConflict("Оплаченное событие нельзя перенести")
                return result
            if existing and existing["kind"] == "expense" and scheduled_date is None:
                after = {**_expense_state(existing), "is_paid": True}
                await _expense_change(repo, today, existing, after, action=action)
                await repo.update(
                    timeline_overrides, timeline_overrides.c.event_key == key, is_paid=True
                )
                return await timeline_response(repo, today, 45)
            if event and not event["editable"]:
                raise BudgetConflict("Это событие рассчитывается автоматически")
            old_date = existing["scheduled_date"] if existing else date.fromisoformat(event["date"])
            if scheduled_date == old_date:
                return result
            new_date = scheduled_date or old_date
            values = {"scheduled_date": new_date, "is_paid": scheduled_date is None}
            if existing:
                await repo.update(
                    timeline_overrides, timeline_overrides.c.event_key == key, **values
                )
            else:
                await repo.insert(timeline_overrides, event_key=key, kind=event["kind"], **values)
            await _record_change(
                repo,
                "timeline_event",
                key,
                {"scheduled_date": old_date.isoformat(), "is_paid": False},
                {"scheduled_date": new_date.isoformat(), "is_paid": values["is_paid"]},
                action=action,
            )
            return await timeline_response(repo, today, 45)

    async def create_expense(
        self, name: str, scheduled_date: date, amount_minor: int, *, key: str | None
    ) -> dict:
        today = self.today()
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            await create_scheduled_expense(repo, today, name, scheduled_date, amount_minor, key=key)
            return await timeline_response(repo, today, 45)

    async def update_expense(self, event_key: str, changes: dict, *, request_key=None) -> dict:
        if scheduled_date := changes.get("date"):
            _expense_date(self.today(), scheduled_date)
        payload = {
            "event": event_key,
            **changes,
            **({"date": scheduled_date.isoformat()} if scheduled_date else {}),
        }
        today = self.today()
        async with self._command(request_key, "update_expense", payload) as (repo, replay):
            if not replay.replayed:
                row = await self._editable_expense(repo, event_key)
                before = _expense_state(row)
                after = {
                    **before,
                    **{key: value for key, value in payload.items() if key != "event"},
                }
                if before != after:
                    await _expense_change(
                        repo,
                        today,
                        row,
                        after,
                        action="update_expense",
                        keep_minor=after["amount_minor"],
                    )
                    await repo.update(
                        timeline_overrides,
                        timeline_overrides.c.event_key == event_key,
                        title=after["name"],
                        scheduled_date=scheduled_date or row["scheduled_date"],
                        amount_minor=after["amount_minor"],
                    )
            return await timeline_response(repo, today, 45)

    async def delete_expense(self, event_key: str, *, request_key=None) -> None:
        async with self._command(request_key, "delete_expense", {"event": event_key}) as (
            repo,
            replay,
        ):
            if replay.replayed:
                return
            row = await self._editable_expense(repo, event_key)
            await _expense_change(
                repo,
                self.today(),
                row,
                {"event_key": event_key, "deleted": True},
                action="delete_expense",
            )
            await repo.session.execute(
                timeline_overrides.delete().where(timeline_overrides.c.event_key == event_key)
            )

    @staticmethod
    async def _editable_expense(repo, event_key):
        row = await repo.get(timeline_overrides, event_key=event_key, kind="expense")
        if row is None:
            raise BudgetNotFound("Расход не найден")
        if row["is_paid"]:
            raise BudgetConflict("Оплаченный расход нельзя изменить или удалить")
        return row

    async def create_fund(self, payload: dict, *, key: str | None) -> int:
        async with self._command(key, "create_fund", payload) as (repo, replay):
            if replay.replayed:
                return int(replay.amount_minor)
            rows = await repo.rows(envelopes)
            if any(row["name"].strip().casefold() == payload["name"].casefold() for row in rows):
                raise BudgetConflict("Категория с таким названием уже есть")
            priority = (
                max((row["priority"] for row in rows if row["layer"] == "sinking_fund"), default=0)
                + 1
            )
            row = await repo.insert(
                envelopes,
                slug=f"fund_{uuid4().hex}",
                layer="sinking_fund",
                account_role="sinking_funds",
                rollover=True,
                control_mode="accumulating",
                priority=priority,
                **payload,
            )
            await audit(
                repo,
                actor="user",
                entity_type="envelope",
                entity_id=row["id"],
                action="create_fund",
                after=payload,
            )
            replay.amount_minor = row["id"]
            return row["id"]

    async def update_envelope(
        self, entity_id: int, changes: dict, *, request_key: str | None = None
    ) -> None:
        month = month_key(self.today())
        payload = {"id": entity_id, "changes": changes}
        async with self._command(request_key, "update_envelope", payload) as (repo, replay):
            if replay.replayed:
                return
            row = await _get(repo, envelopes, entity_id)
            if "fund_limit_minor" in changes and row["layer"] != "sinking_fund":
                raise ValueError("Предел накопления доступен только для фондов")
            if row["layer"] == "mandatory" and "due_day" in changes and changes["due_day"] is None:
                raise ValueError("Для обязательного платежа нужен день месяца")
            before = _state(row, changes)
            if before == changes:
                return
            if "monthly_plan_minor" in changes:
                open_months = [
                    period["year_month"]
                    for period in await repo.rows(
                        budget_periods,
                        budget_periods.c.year_month >= month,
                        budget_periods.c.status == "open",
                    )
                ]
                if row["slug"] == "health_fixed":
                    exceptions = {
                        entry["event_key"]
                        for entry in await repo.rows(
                            timeline_overrides, timeline_overrides.c.kind == "bill"
                        )
                    }
                    open_months = [
                        key for key in open_months if f"bill:{entity_id}:{key}:0" not in exceptions
                    ]
                if open_months:
                    await repo.lock_financial_state(open_months)
                    await repo.update(
                        envelope_period_state,
                        envelope_period_state.c.envelope_id == entity_id,
                        envelope_period_state.c.year_month.in_(open_months),
                        plan_snapshot_minor=changes["monthly_plan_minor"],
                    )
            await repo.update(envelopes, envelopes.c.id == entity_id, **changes)
            await _record_change(repo, "envelope", entity_id, before, changes)

    async def create_goal(self, payload: dict, *, key: str | None) -> int:
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            duplicate = await _duplicate_create(repo, key, "create_goal", payload)
            if duplicate is not None:
                return int(duplicate)
            if self.expected_version is not None and self.expected_version != await budget_version(
                repo, self.today()
            ):
                raise BudgetConflict("Бюджет изменился. Откройте форму заново.")
            _check_goal_stages(payload)
            fields = dict(payload)
            source = fields.pop("from_fund", None)
            row = await repo.insert(one_off_goals, slug=f"goal_{uuid4().hex}", **fields)
            await audit(
                repo,
                actor="user",
                entity_type="one_off_goal",
                entity_id=row["id"],
                action="create_goal",
                after=payload,
                key=key,
            )
            if source:
                await _move_goal_reserve(
                    repo, self.today(), row["id"], source["fund_id"], source["amount_minor"]
                )
            return row["id"]

    async def update_goal(
        self, entity_id: int, changes: dict, *, cancel: bool = False, request_key: str | None = None
    ) -> None:
        payload = {"id": entity_id, "changes": changes, "cancel": cancel}
        async with self._command(request_key, "update_goal", payload) as (repo, replay):
            if replay.replayed:
                return
            row = await _get(repo, one_off_goals, entity_id)
            changes = dict(changes)
            source = changes.pop("from_fund", None)
            complete = changes.get("status") == "completed"
            if source and (complete or cancel):
                raise BudgetConflict("Закрываемую цель нельзя пополнить")
            if row["status"] in {"completed", "cancelled"}:
                if (cancel and row["status"] == "cancelled") or (
                    changes == {"status": "completed"} and row["status"] == "completed"
                ):
                    return
                raise BudgetConflict("Цель уже закрыта")
            if source or (
                "target_amount_minor" in changes
                and changes["target_amount_minor"] != row["target_amount_minor"]
            ):
                pending = await repo.session.scalar(
                    select(allocation_plan_items.c.id)
                    .join(
                        allocation_plans, allocation_plans.c.id == allocation_plan_items.c.plan_id
                    )
                    .where(
                        allocation_plans.c.status == "proposed",
                        allocation_plan_items.c.one_off_goal_id == entity_id,
                    )
                    .limit(1)
                )
                if pending:
                    raise BudgetConflict("Сначала разберите ожидающий план дохода с этой целью")
            if complete or cancel:
                await _return_unused_goal_funds(repo, self.today(), entity_id)
            if cancel:
                changes = {"status": "cancelled"}
            else:
                if "status" in changes and not complete:
                    raise ValueError("Поддерживается только завершение цели")
                _check_goal_stages({**row, **changes})
                if "target_amount_minor" in changes and not complete:
                    funded, _ = (await goal_posting_totals(repo, entity_id)).get(entity_id, (0, 0))
                    changes = {
                        **changes,
                        "status": "funded"
                        if funded >= changes["target_amount_minor"]
                        else "active",
                    }
            before = _state(row, changes)
            if before != changes:
                await repo.update(one_off_goals, one_off_goals.c.id == entity_id, **changes)
                await _record_change(
                    repo,
                    "one_off_goal",
                    entity_id,
                    before,
                    changes,
                    action="cancel_goal"
                    if cancel
                    else "complete_goal"
                    if complete
                    else "update_goal",
                )

            if source:
                await _move_goal_reserve(
                    repo, self.today(), entity_id, source["fund_id"], source["amount_minor"]
                )

    async def replace_bindings(
        self, requested: list[dict], *, request_key: str | None = None
    ) -> None:
        ordered = sorted(requested, key=lambda item: (item["account_id"], item["role"]))
        async with self._command(request_key, "replace_bindings", {"bindings": ordered}) as (
            repo,
            replay,
        ):
            if replay.replayed:
                return
            account_rows = {row["id"]: row for row in await repo.rows(accounts)}
            incoming = {(item["account_id"], item["role"]): item for item in requested}
            if len(incoming) != len(requested):
                raise ValueError("Роль счёта указана дважды")
            account_to_roles = defaultdict(set)
            primaries = {}
            for item in requested:
                account_id, role = item["account_id"], item["role"]
                row = account_rows.get(account_id)
                if row is None:
                    raise BudgetNotFound("Счёт не найден")
                if role != "ignored" and (
                    not row["is_active"] or row["is_archived"] or row["currency"] != "RUB"
                ):
                    raise ValueError("Для этой роли нужен активный рублёвый счёт")
                account_to_roles[account_id].add(role)
                if item["is_primary"]:
                    if role not in PRIMARY_ROLES or role in primaries:
                        raise ValueError("Для каждой основной роли нужен один основной счёт")
                    primaries[role] = account_id
            for roles in account_to_roles.values():
                if "ignored" in roles and len(roles) > 1:
                    raise ValueError("У игнорируемого счёта не может быть других ролей")
            if primaries.keys() != PRIMARY_ROLES:
                raise ValueError("Задайте по одному основному счёту для каждой из четырёх ролей")
            primary_roles_by_account = defaultdict(set)
            for role, account_id in primaries.items():
                primary_roles_by_account[account_id].add(role)
            for roles in primary_roles_by_account.values():
                if len(roles) > 1 and roles != {"gateway", "sinking_funds"}:
                    raise ValueError("Общий счёт допускается для Шлюза и Фондов")
            for account_id, row in account_rows.items():
                if row["is_archived"]:
                    incoming[account_id, "ignored"] = {
                        "account_id": account_id,
                        "role": "ignored",
                        "is_primary": False,
                    }
            current = {
                (item["account_id"], item["role"]): _state(
                    item, ("account_id", "role", "is_primary")
                )
                for item in await repo.rows(account_role_bindings)
            }
            if current == incoming:
                return
            # Release changed unique primary roles before inserting replacements.
            for pair in sorted(current):
                if current[pair] != incoming.get(pair):
                    await repo.session.execute(
                        account_role_bindings.delete().where(
                            account_role_bindings.c.account_id == pair[0],
                            account_role_bindings.c.role == pair[1],
                        )
                    )
            for pair in sorted(incoming):
                if incoming[pair] != current.get(pair):
                    await repo.insert(account_role_bindings, **incoming[pair])
            await _record_change(
                repo,
                "account_role_bindings",
                "all",
                {"bindings": [current[key] for key in sorted(current)]},
                {"bindings": [incoming[key] for key in sorted(incoming)]},
                action="replace_bindings",
            )

    async def update_rule(
        self, entity_id: int, changes: dict, *, delete: bool = False, request_key: str | None = None
    ) -> None:
        payload = {"id": entity_id, "changes": changes, "delete": delete}
        async with self._command(request_key, "update_rule", payload) as (repo, replay):
            if replay.replayed:
                return
            row = await _get(repo, merchant_rules, entity_id)
            if delete:
                changes = {"is_active": False, "auto_approve": False}
            combined = {**row, **changes}
            if combined["auto_approve"] and (
                combined["never_auto_approve"] or not combined["is_active"]
            ):
                raise BudgetConflict("Автоподтверждение для этого правила недоступно")
            if combined["action"] == "classify":
                envelope_id = combined["target_envelope_id"]
                if envelope_id is None or (
                    "target_envelope_id" in changes
                    and not await repo.get(envelopes, id=envelope_id, is_active=True)
                ):
                    raise ValueError("Выберите активный конверт")
            for lo, hi in (("min_amount_minor", "max_amount_minor"), ("day_start", "day_end")):
                if (
                    combined[lo] is not None
                    and combined[hi] is not None
                    and combined[lo] > combined[hi]
                ):
                    raise ValueError("Некорректный диапазон в правиле")
            before = _state(row, changes)
            if before != changes:
                await repo.update(merchant_rules, merchant_rules.c.id == entity_id, **changes)
                await _record_change(
                    repo,
                    "merchant_rule",
                    entity_id,
                    before,
                    changes,
                    action="delete_rule" if delete else "update_rule",
                )

    async def settle_reimbursement(
        self,
        raw_tx_id: int,
        amount_minor: int | None = None,
        *,
        request_key: str | None = None,
        expense_raw_tx_id=None,
        previous_minor=None,
    ) -> int:
        payload = {"id": raw_tx_id, "amount_minor": amount_minor}
        if expense_raw_tx_id is not None:
            payload["expense_raw_tx_id"] = expense_raw_tx_id
        if previous_minor is not None:
            payload["previous_minor"] = previous_minor
        async with self._command(request_key, "settle_reimbursement", payload) as (repo, replay):
            if replay.amount_minor is not None:
                return replay.amount_minor
            row = await _get(repo, raw_transactions, raw_tx_id)
            if row["is_deleted"]:
                raise BudgetNotFound("Операция удалена")
            if row["missing_in_latest_sync"] or row["account_to_id"] == row["account_from_id"]:
                raise BudgetConflict("Операция недоступна для возмещения")
            await ensure_states(repo, [month_key(row["tx_date"])])
            replay.amount_minor = await post_settlement(
                repo,
                row,
                key=f"webapp:reimbursement:{raw_tx_id}"
                + (f":{previous_minor}" if previous_minor else ""),
                expense_raw_tx_id=expense_raw_tx_id,
                previous_minor=previous_minor,
                maximum_minor=amount_minor,
            )
            return replay.amount_minor

    async def reconcile_account_balance(
        self, account_id: int, mode: str, envelope_id: int | None = None, *, request_key=None
    ) -> int:
        payload = {"account_id": account_id, "mode": mode, "envelope_id": envelope_id}
        async with self._command(request_key, "reconcile_balance", payload) as (repo, replay):
            if replay.amount_minor is not None:
                return replay.amount_minor
            day = self.today()
            month = month_key(day)
            reconciliation = await audit_account_balances(repo, day)
            if reconciliation.review_count:
                raise BudgetConflict("Сначала разберите операции в Telegram")
            check = next(
                (item for item in reconciliation.accounts if item.account_id == account_id), None
            )
            if check is None:
                raise BudgetNotFound("Счёт не участвует в сверке")
            difference = check.difference_minor
            if not difference:
                replay.amount_minor = 0
                return 0

            await ensure_states(repo, [month])
            account_note = f"{ACCOUNT_ADJUSTMENT}{account_id}"
            postings = []
            if check.mirror_discrepancy:
                raise BudgetConflict("Сначала проверьте переводы между Картой и Шлюзом")
            if mode == "allocate_envelope":
                if difference < 0 or "daily" not in check.components_minor:
                    raise BudgetConflict("В конверт можно добавить только лишние деньги на Карте")
                if envelope_id is None:
                    raise BudgetConflict("Выберите повседневный конверт")
                envelope = await _get(repo, envelopes, envelope_id)
                if not (
                    envelope["is_active"]
                    and envelope["layer"] == "daily"
                    and envelope["account_role"] == "daily_card"
                ):
                    raise BudgetConflict("Выберите активный повседневный конверт")
                postings.append(
                    Posting(
                        "allocation",
                        difference,
                        envelope_id,
                        month,
                        note="balance_reconcile_excess",
                    )
                )
                action = "reconcile_to_envelope"
            elif mode == "adjust_buffer":
                action = "reconcile_account_buffer"
                if "savings" in check.components_minor and difference > 0:
                    postings.append(
                        Posting("savings_in", difference, note="balance_reconcile_savings")
                    )
                else:
                    postings.append(
                        Posting(
                            "adjustment",
                            difference,
                            note=account_note,
                            projection_entry_type="allocation",
                        )
                    )
            else:
                raise BudgetConflict("Неизвестный способ сверки")

            audit_id = await audit(
                repo,
                actor="user",
                entity_type="account",
                entity_id=account_id,
                action=action,
                before={"bank_minor": check.bank_minor, "budget_minor": check.budget_minor},
                after={**payload, "amount_minor": difference, "year_month": month},
            )
            await write_postings(repo, postings, audit_id=audit_id, day=day)
            await repo.session.execute(select(func.pg_notify(REVIEW_PREDICTIONS_CHANNEL, "")))
            replay.amount_minor = difference
            return difference

    async def reallocation_options(self, target_envelope_id: int) -> dict:
        async with self.db.transaction() as repo:
            return await _reallocation_options(repo, target_envelope_id, month_key(self.today()))

    async def reallocate(
        self,
        target_envelope_id: int,
        source_kind: str,
        source_id: int,
        amount_minor: int,
        *,
        request_key: str | None = None,
    ) -> int:
        if type(amount_minor) is not int or amount_minor <= 0:
            raise ValueError("Сумма покрытия должна быть положительной")
        if source_kind not in ("goal", "fund", "daily"):
            raise ValueError("Выберите фонд или разовую цель")
        day = self.today()
        payload = {
            "target_envelope_id": target_envelope_id,
            "source_kind": source_kind,
            "source_id": source_id,
            "amount_minor": amount_minor,
        }
        async with self._command(request_key, "reallocate", payload) as (repo, replay):
            if replay.replayed:
                return replay.amount_minor
            await _move_reserve(repo, day, payload)
            replay.amount_minor = amount_minor
            return amount_minor

    async def cover_daily(
        self, target_envelope_id: int, parts: list[dict], *, request_key: str | None = None
    ) -> int:
        day = self.today()
        payload = {"target_envelope_id": target_envelope_id, "parts": parts}
        async with self._command(request_key, "cover_daily", payload) as (repo, replay):
            if replay.replayed:
                return replay.amount_minor
            replay.amount_minor = await _cover_daily(repo, day, target_envelope_id, parts)
            return replay.amount_minor

    async def preview_purchase(self, row, target_id):
        async with self.db.transaction() as repo:
            return await _purchase_quote(repo, self.today(), row, target_id)

    async def confirm_purchase(
        self, raw_id, revision, quote, parts, *, key, actor_name, actor_user_id
    ):
        day = self.today()
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            row = await load_raw(
                repo, raw_id, expected_revision=revision, for_update=True, require_pending=True
            )
            target = quote["target"]
            if not parts or quote != await _purchase_quote(repo, day, row, target):
                raise BudgetConflict("Остатки изменились. Нажмите «Пересчитать».")
            await classify_confirmed(
                repo,
                row,
                {target: row["outcome_minor"]},
                key=key,
                action="expense",
                actor="user",
                actor_name=actor_name,
                actor_user_id=actor_user_id,
                note="Покупка с покрытием из категорий карты",
            )
            await _cover_daily(repo, day, target, parts)


async def _purchase_quote(repo, day, row, target_id):
    if (
        row["tx_type"] != "expense"
        or row["review_status"] != "pending_review"
        or month_key(row["tx_date"]) != month_key(day)
        or row["is_deleted"]
        or row["missing_in_latest_sync"]
    ):
        return None
    target = await _get(repo, envelopes, target_id)
    if (
        not target["is_active"]
        or target["layer"] != "daily"
        or target["account_role"] != "daily_card"
    ):
        return None
    if (await primary_accounts(repo)).get("daily_card") != row["account_from_id"]:
        return None
    options = await _reallocation_options(
        repo, target_id, month_key(day), pending=row["outcome_minor"]
    )
    if not options["sources"]:
        return None
    return {
        **options,
        "target": target_id,
        "amount": row["outcome_minor"],
        "updated": row["updated_at"].isoformat(),
        "day": day.isoformat(),
    }


async def _cover_daily(repo, day, target, parts):
    if not parts or len(parts) > 32 or len({p["source_id"] for p in parts}) != len(parts):
        raise ValueError("Выберите разные категории")
    for part in parts:
        amount = part["amount_minor"]
        if type(amount) is not int or amount <= 0:
            raise ValueError("Укажите положительную сумму")
        await _move_reserve(
            repo,
            day,
            {
                "source_kind": "daily",
                "target_envelope_id": target,
                "source_id": part["source_id"],
                "amount_minor": amount,
            },
        )
    return sum(p["amount_minor"] for p in parts)


async def _move_reserve(repo, day, payload):
    month = month_key(day)
    target_envelope_id = payload["target_envelope_id"]
    source_kind = payload["source_kind"]
    source_id = payload["source_id"]
    amount_minor = payload["amount_minor"]
    period = await repo.get(budget_periods, year_month=month)
    if period and period["status"] == "closed":
        raise BudgetConflict("Месяц уже закрыт")
    await ensure_states(repo, [month])
    options = await _reallocation_options(repo, target_envelope_id, month)
    if amount_minor > options["deficit_minor"]:
        raise BudgetConflict("Сумма превышает текущий дефицит")
    table = one_off_goals if source_kind == "goal" else envelopes
    source = await _get(repo, table, source_id)
    donor = next(
        (
            item
            for item in options["sources"]
            if item["kind"] == source_kind and item["id"] == source_id
        ),
        None,
    )
    if donor is None or amount_minor > donor["available_minor"]:
        raise BudgetConflict("В выбранном источнике недостаточно свободных средств")
    kind = "daily" if source_kind == "daily" else "fund"
    changes = {**payload, "year_month": month}
    if source_kind == "daily":
        # Move this month's target as well, so the next income won't refill the donor.
        state = await repo.get(envelope_period_state, year_month=month, envelope_id=source_id)
        shift = min(amount_minor, state["plan_snapshot_minor"])
        for key, delta in ((source_id, -shift), (target_envelope_id, shift)):
            await repo.update(
                envelope_period_state,
                envelope_period_state.c.year_month == month,
                envelope_period_state.c.envelope_id == key,
                plan_snapshot_minor=envelope_period_state.c.plan_snapshot_minor + delta,
            )
        changes["plan_shift_minor"] = shift
    if source_kind == "goal" and source["status"] == "funded":
        funded, _ = (await goal_posting_totals(repo, source_id))[source_id]
        if funded - amount_minor < source["target_amount_minor"]:
            await repo.update(one_off_goals, one_off_goals.c.id == source_id, status="active")
            changes["goal_status"] = "active"
    audit_id = await audit(
        repo,
        actor="user",
        entity_type="envelope",
        entity_id=target_envelope_id,
        action="reallocate",
        reason=f"cover_{kind}_deficit",
        before={
            "deficit_minor": options["deficit_minor"],
            "source_available_minor": donor["available_minor"],
            **({"goal_status": source["status"]} if source_kind == "goal" else {}),
        },
        after=changes,
    )
    await write_postings(
        repo,
        (
            Posting(
                "adjustment",
                -amount_minor,
                envelope_id=source_id if source_kind != "goal" else None,
                goal_id=source_id if source_kind == "goal" else None,
                projection_entry_type="allocation",
            ),
            Posting("allocation", amount_minor, envelope_id=target_envelope_id),
        ),
        audit_id=audit_id,
        day=day,
        note=f"cover_{kind}_deficit",
    )


async def _reallocation_options(repo, target_id: int, month: str, *, pending: int = 0) -> dict:
    target = await _get(repo, envelopes, target_id)
    if (
        target["is_active"]
        and target["layer"] == "daily"
        and target["account_role"] == "daily_card"
    ):
        balances = {
            s.envelope_id: s.allocated_minor - s.spent_minor
            for s in await read_states(repo, [month])
        }
        deficit = max(0, pending - balances.get(target_id, 0))
        sources = []
        if deficit:
            for row in await repo.rows(
                envelopes,
                envelopes.c.layer == "daily",
                envelopes.c.is_active.is_(True),
                envelopes.c.account_role == "daily_card",
                envelopes.c.id != target_id,
                order_by=(envelopes.c.priority, envelopes.c.id),
            ):
                if (available := balances.get(row["id"], 0)) > 0:
                    sources.append(
                        {
                            "kind": "daily",
                            "id": row["id"],
                            "name": row["name"],
                            "available_minor": available,
                        }
                    )
        return {"deficit_minor": deficit, "sources": sources}
    if target["layer"] != "sinking_fund" or not target["is_active"]:
        raise BudgetConflict("Выберите активный фонд или повседневную категорию")
    balances = await read_prior_rollover_balances(repo, month)
    for state in await read_states(repo, [month]):
        balances[state.envelope_id] = balances.get(state.envelope_id, 0) + state.available_minor
    deficit = max(0, -balances.get(target_id, 0))
    sources = []
    if deficit:
        goals = await goal_posting_totals(repo)
        for row in await repo.rows(
            one_off_goals,
            one_off_goals.c.status.in_(("active", "funded")),
            order_by=(one_off_goals.c.priority, one_off_goals.c.id),
        ):
            funded, spent = goals.get(row["id"], (0, 0))
            if funded > spent:
                sources.append(
                    {
                        "kind": "goal",
                        "id": row["id"],
                        "name": row["name"],
                        "available_minor": funded - spent,
                    }
                )
        for row in await repo.rows(
            envelopes,
            envelopes.c.id != target_id,
            envelopes.c.layer == "sinking_fund",
            envelopes.c.is_active.is_(True),
            order_by=(envelopes.c.priority, envelopes.c.id),
        ):
            available = balances.get(row["id"], 0)
            if available > 0:
                sources.append(
                    {
                        "kind": "fund",
                        "id": row["id"],
                        "name": row["name"],
                        "available_minor": available,
                    }
                )
    return {"deficit_minor": deficit, "sources": sources}


def _check_goal_stages(goal: dict) -> None:
    if goal.get("preferred_day"):
        try:
            date.fromisoformat(f"{goal['target_month']}-{goal['preferred_day']:02d}")
        except ValueError as exc:
            raise ValueError("В выбранном месяце нет такого числа") from exc
    if goal["funding_mode"] == "split_by_income" and (
        goal.get("stage_day") is None or goal.get("stage_percent") is None
    ):
        raise ValueError("Для цели в два этапа укажите день и долю первого этапа")
