from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from datetime import date, timedelta
from functools import partial
from hashlib import sha256

import structlog
from sqlalchemy import String, cast, select, true
from sqlalchemy.exc import SQLAlchemyError

from app.application.baseline_service import baseline_boundary, read_baseline
from app.application.budget_service import envelope_display_name
from app.application.ledger_store import audit, existing_action, primary_accounts
from app.application.sync_service import SyncResult
from app.application.waterfall_service import PlanReconciliationRequired, WaterfallService
from app.infrastructure.db.models import (
    accounts,
    allocation_plan_items,
    allocation_plans,
    audit_log,
    envelopes,
    income_sources,
    one_off_goals,
    raw_transactions,
    telegram_messages,
    timeline_overrides,
)
from app.interfaces.telegram.audit import LoggedTelegram
from app.interfaces.telegram.formatting import (
    WATERFALL_LAYERS,
    HtmlText,
    _waterfall_layer,
    html_heading,
    money,
    short_day,
    waterfall_card,
)
from app.interfaces.telegram.reviews import decimal_amount, identifier
from app.interfaces.telegram.transport import Button, MessageGone, MessageUnchanged
from app.worker import ensure_fresh_sync

log = structlog.get_logger(__name__)
type Sync = Callable[[date], Awaitable[SyncResult]]
type FreshSync = Callable[[date], Awaitable[bool | None]]
_DECISIONS = ("expense", "refund", "ignore", "income", "passive_income")
_PLAN_KEYBOARD = (
    ("apply", "✓ Перевёл и применил"),
    ("details", "Детали по конвертам"),
    ("change", "Изменить"),
    ("defer", "Отложить"),
    ("recalculate", "Пересчитать"),
)
_ROLE_NAMES = {
    "daily_card": "Повседневная карта",
    "gateway": "Шлюз",
    "savings": "Накопления",
    "sinking_funds": "Фонды",
}
_ITEM_NAMES = {
    "savings": "Накопления",
    "gap_reserve": "Резерв до дохода",
    "credit_card_payoff": "Погашение кредитки",
}


def _account_name(account, role_title: str | None) -> str:
    title = role_title or account["title"].replace("(КРЕДИТКА)", "(кредитка)")
    bank = (account["institution"] or "").strip()
    if bank and not title.casefold().endswith(f" · {bank.casefold()}"):
        return f"{title} · {bank}"
    return title


def _item_name(item, envelope_names, goal_names, expense_names) -> str:
    return (
        envelope_names.get(item["envelope_id"])
        or goal_names.get(item["one_off_goal_id"])
        or expense_names.get(item["reason"])
        or _ITEM_NAMES.get(item["target_type"], "Резерв")
    )


async def _expense_names(repo, items):
    keys = [item["reason"] for item in items if item["reason"].startswith("expense:")]
    return (
        {
            row["event_key"]: row["title"]
            for row in await repo.rows(timeline_overrides, timeline_overrides.c.event_key.in_(keys))
        }
        if keys
        else {}
    )


class WaterfallUI:
    def __init__(
        self,
        db,
        client: LoggedTelegram,
        *,
        sync: Sync,
        group_seconds: int,
        cleanup: bool = True,
        fresh_sync: FreshSync | None = None,
    ):
        self.db = db
        self.client = client
        self.sync = sync
        self.fresh_sync = fresh_sync or partial(ensure_fresh_sync, db)
        self.waterfall = WaterfallService(db)
        self.group_delay = timedelta(seconds=group_seconds)
        self.cleanup = cleanup

    async def propose_due(self, now):
        latest = (
            select(audit_log.c.entity_id, audit_log.c.action, audit_log.c.created_at)
            .where(
                audit_log.c.entity_type == "raw_transaction",
                audit_log.c.action.in_(_DECISIONS),
            )
            .distinct(audit_log.c.entity_id)
            .order_by(audit_log.c.entity_id, audit_log.c.id.desc())
            .subquery()
        )
        async with self.db.transaction() as repo:
            baseline = await read_baseline(repo)
            boundary = baseline_boundary(baseline) if baseline else None
            plans = await repo.rows(
                allocation_plans,
                allocation_plans.c.status.in_(
                    ("proposed", "applied", "modified_and_applied", "rejected")
                ),
            )
            if any(plan["status"] == "proposed" for plan in plans):
                return []
            assigned = {raw_id for plan in plans for raw_id in plan["trigger_raw_tx_ids"]}
            query = (
                select(raw_transactions.c.id, raw_transactions.c.tx_date, latest.c.created_at)
                .join(latest, latest.c.entity_id == cast(raw_transactions.c.id, String))
                .where(
                    latest.c.action == "income",
                    raw_transactions.c.review_status == "confirmed",
                    raw_transactions.c.is_hold.is_(False),
                    raw_transactions.c.is_deleted.is_(False),
                    raw_transactions.c.missing_in_latest_sync.is_(False),
                    raw_transactions.c.id.not_in(assigned),
                    ~boundary.before(raw_transactions.c) if boundary else true(),
                )
                .order_by(
                    raw_transactions.c.tx_date,
                    raw_transactions.c.created_at,
                    raw_transactions.c.zenmoney_tx_id,
                )
            )
            receipts = list(await repo.session.execute(query))
        groups = defaultdict(list)
        for raw_id, day, confirmed in receipts:
            groups[day].append((raw_id, confirmed))
        results = []
        for day, grouped in groups.items():
            if max(confirmed for _, confirmed in grouped) + self.group_delay > now:
                continue
            ids = sorted(raw_id for raw_id, _ in grouped)
            key = sha256(",".join(str(raw_id) for raw_id in ids).encode()).hexdigest()
            if baseline:
                key = f"baseline-{baseline['id']}:{key}"
            try:
                await self.waterfall.propose(
                    ids, as_of=day, idempotency_key=f"telegram:group:{key}"
                )
                break
            except ValueError as exc:
                issue_key = f"telegram:proposal_issue:{key}"
                async with self.db.transaction() as repo:
                    await repo.lock_sync()
                    first = not await existing_action(repo, issue_key)
                    if first:
                        await audit(
                            repo,
                            actor="waterfall_engine",
                            entity_type="waterfall_group",
                            entity_id=key,
                            action="telegram_proposal_blocked",
                            key=issue_key,
                            after={"receipt_ids": ids, "reason": str(exc)},
                        )
                if first:
                    results.append((ids[0], len(ids)))
        return results

    async def unsent(self, chat: int) -> list[int]:
        audited = select(telegram_messages.c.related_plan_id).where(
            telegram_messages.c.chat_id == chat,
            telegram_messages.c.direction.in_(("outbound", "edited")),
            telegram_messages.c.message_type == "waterfall_plan",
            telegram_messages.c.related_plan_id.is_not(None),
            telegram_messages.c.telegram_message_id.is_not(None),
            telegram_messages.c.raw_payload["delivery"].astext == "confirmed",
            telegram_messages.c.raw_payload["context"]["flow"].astext == "waterfall",
        )
        async with self.db.transaction() as repo:
            return list(
                await repo.session.scalars(
                    select(allocation_plans.c.id)
                    .where(
                        allocation_plans.c.status == "proposed",
                        allocation_plans.c.id.not_in(audited),
                    )
                    .order_by(allocation_plans.c.id)
                    .limit(8)
                )
            )

    async def show_latest(self, chat: int, today: date) -> None:
        await self.fresh_sync(today)
        async with self.db.transaction() as repo:
            latest = await repo.session.scalar(
                select(allocation_plans.c.id)
                .where(allocation_plans.c.status == "proposed")
                .order_by(allocation_plans.c.id.desc())
                .limit(1)
            )
        if latest is None:
            await self.client.send(
                chat,
                "Неприменённых планов нет. Все поступления распределены.",
                context={"flow": "command_plan"},
            )
        else:
            await self.show(chat, latest)

    async def _read(self, plan_id: int, *, extra_account_ids: Iterable[int] = ()):
        async with self.db.transaction() as repo:
            plan = await repo.get(allocation_plans, id=plan_id)
            if plan is None:
                raise ValueError("План не найден")
            summary = plan["transfer_summary"]
            ids = {i["account_id"] for i in summary["retained"]}
            ids.update(extra_account_ids)
            for transfer in summary["transfers"]:
                ids.update((transfer["account_from_id"], transfer["account_to_id"]))
            roles = await primary_accounts(repo)
            ids.update(roles.values())
            account_rows = await repo.rows(accounts, accounts.c.id.in_(ids))
            gateway = roles.get("gateway")
            titles = {roles[role]: title for role, title in _ROLE_NAMES.items() if role in roles}
            shared_account = gateway if gateway == roles.get("sinking_funds") else None
            if shared_account is not None:
                titles[shared_account] = "Шлюз + Фонды"
            for account in account_rows:
                account_id = account["id"]
                if account_id not in (shared_account, roles.get("savings")):
                    continue
                if account["title"].casefold().replace("ё", "е") == "накопительный счет":
                    purpose = "расходы" if account_id == shared_account else "сбережения"
                    balance = money(account["current_balance_minor"])
                    titles[account_id] = f"{account['title']} ({purpose}, остаток {balance})"
            account_names = {
                account["id"]: _account_name(account, titles.get(account["id"]))
                for account in account_rows
            }
            raw = await repo.rows(
                raw_transactions,
                raw_transactions.c.id.in_(plan["trigger_raw_tx_ids"]),
                order_by=(
                    raw_transactions.c.tx_date,
                    raw_transactions.c.created_at,
                    raw_transactions.c.zenmoney_tx_id,
                ),
            )
            source_rows = await repo.rows(income_sources)
            sources = {row["id"]: row["name"] for row in source_rows}
            names = [
                sources.get(row["income_source_id"]) or row["payee"] or "Другой доход"
                for row in raw
            ]
            items = await self._items(repo, plan_id)
            envelope_names = {
                row["id"]: envelope_display_name(row["slug"], row["name"])
                for row in await repo.rows(envelopes)
            }
            goal_names = {row["id"]: row["name"] for row in await repo.rows(one_off_goals)}
            expense_names = await _expense_names(repo, items)
            items = [
                dict(item, display_name=_item_name(item, envelope_names, goal_names, expense_names))
                for item in sorted(items, key=lambda item: item["id"])
            ]
            funding = plan["basis"].get("funding") or {}
            transfers = {
                int(raw_id): amount for raw_id, amount in funding.get("transfers", {}).items()
            }
            on_gateway = 0
            if gateway is not None and transfers:
                for transfer in await repo.rows(
                    raw_transactions, raw_transactions.c.id.in_(transfers)
                ):
                    on_gateway += transfers[transfer["id"]] * (
                        (transfer["account_to_id"] == gateway)
                        - (transfer["account_from_id"] == gateway)
                    )
                on_gateway = max(
                    0, min(on_gateway, funding.get("sources", {}).get(str(gateway), 0))
                )
            return (
                plan,
                account_names,
                names,
                items,
                {
                    "already_on_gateway_minor": on_gateway,
                    "pre_plan_daily_spent_minor": sum(funding.get("spending", {}).values()),
                    "daily_card_account_id": roles.get("daily_card"),
                    "shared_account_id": shared_account,
                },
            )

    async def show(self, chat: int, plan_id: int, message_id: int | None = None) -> None:
        plan, names, receipts, items, funding = await self._read(plan_id)
        keyboard = tuple(
            (Button(label, f"p:{action}:{plan_id}"),) for action, label in _PLAN_KEYBOARD
        )
        text = waterfall_card(plan, names, receipts, items, **funding)
        meta = {"kind": "waterfall_plan", "plan_id": plan_id, "context": {"flow": "waterfall"}}
        if message_id is not None:
            try:
                await self.client.edit(chat, message_id, text, keyboard, **meta)
                return
            except MessageUnchanged:
                return
            except MessageGone:
                pass
        await self.client.send(chat, text, keyboard, **meta)

    async def _items(self, repo, plan_id: int):
        return await repo.rows(
            allocation_plan_items,
            allocation_plan_items.c.plan_id == plan_id,
            order_by=(allocation_plan_items.c.priority_tier, allocation_plan_items.c.id),
        )

    async def _details(self, plan_id: int, heading: str, *, editable: bool) -> HtmlText:
        async with self.db.transaction() as repo:
            items = await self._items(repo, plan_id)
            envelope_names = {
                row["id"]: envelope_display_name(row["slug"], row["name"])
                for row in await repo.rows(envelopes)
            }
            goals = {row["id"]: row["name"] for row in await repo.rows(one_off_goals)}
            expense_names = await _expense_names(repo, items)
        groups: dict[str, list[str]] = {title: [] for title in WATERFALL_LAYERS}
        for item in items:
            name = _item_name(item, envelope_names, goals, expense_names)
            prefix = f"#{item['id']} · " if editable else ""
            layer = _waterfall_layer(item)
            groups[layer].append(
                f"{prefix}{name} · {money(item['amount_minor'])} · {item['year_month']}"
            )
        result = html_heading(
            heading,
            "Сохраните общую сумму. Обязательные платежи уже учтены." if editable else "",
        )
        parts = list(result.parts)
        for title, lines in groups.items():
            if lines:
                parts.extend((("", "\n\n"), ("b", title), ("", "\n" + "\n".join(lines))))
        return HtmlText(tuple(parts))

    async def finish_shared(self, chat: int, plan_id: int) -> None:
        plan, *_ = await self._read(plan_id)
        await self._finish(chat, None, plan)

    async def _finish(self, chat: int, message_id: int | None, plan) -> None:
        plan_id = plan["id"]
        message_ids = {message_id} if message_id is not None else set()
        if self.cleanup or message_id is None:
            async with self.db.transaction() as repo:
                plan_ids = {plan_id}
                older_id = plan["basis"].get("supersedes")
                while older_id and older_id not in plan_ids:
                    plan_ids.add(older_id)
                    parent = await repo.get(allocation_plans, id=older_id)
                    if parent is None:
                        break
                    older_id = parent["basis"].get("supersedes")
                payload = telegram_messages.c.raw_payload
                message_ids.update(
                    await repo.session.scalars(
                        select(telegram_messages.c.telegram_message_id).where(
                            telegram_messages.c.chat_id == chat,
                            telegram_messages.c.telegram_message_id.is_not(None),
                            telegram_messages.c.related_plan_id.in_(plan_ids),
                            telegram_messages.c.message_type == "waterfall_plan",
                            telegram_messages.c.direction.in_(("outbound", "edited")),
                            payload["context"]["flow"].astext.in_(
                                (
                                    "waterfall",
                                    "waterfall_reconcile",
                                    "details",
                                    "change",
                                    "change_done",
                                )
                            ),
                        )
                    )
                )
        for current in sorted(message_ids):
            await self.client.finish(
                chat,
                current,
                html_heading("✓ План применён"),
                cleanup=self.cleanup,
                kind="waterfall_plan",
                plan_id=plan_id,
                context={"flow": "waterfall_done"},
            )

    async def _show_reconciliation(
        self, chat: int, plan_id: int, message_id: int, *, sync_failed: bool = False
    ) -> None:
        matches = await self.waterfall.reconciliation(plan_id)
        _, names, *_ = await self._read(
            plan_id,
            extra_account_ids=(account for match in matches for account in match.via_accounts),
        )
        matched_count = sum(match.matched for match in matches)
        text = [f"Найдено переводов: {matched_count} из {len(matches)}"]
        if sync_failed:
            text.append("Zenmoney недоступен · показаны последние данные")
        for match in matches:
            if match.matched:
                state = "✓ Найден перевод"
                if match.via_accounts:
                    route = " → ".join(names[account] for account in match.via_accounts)
                    state += f" (через {route})"
            elif match.ambiguous:
                state = "Несколько похожих переводов"
            else:
                state = "Перевод пока не найден"
            text.extend(
                (
                    f"{state} · {money(match.amount_minor)}",
                    f"{names[match.origin]} → {names[match.destination]}",
                )
            )
        keyboard = [
            (Button("Проверить переводы", f"p:check:{plan_id}"),),
            (Button("Детали по конвертам", f"p:details:{plan_id}"),),
        ]
        if matched_count and matched_count == len(matches):
            keyboard.insert(0, (Button("✓ Применить исходный план", f"p:reconcile:{plan_id}"),))
        else:
            text.extend(
                (
                    "",
                    "Если переводы уже сделаны, можно применить план. Бот проверит их после синхронизации.",
                )
            )
            keyboard[0:0] = [
                (Button("✓ Я всё перевёл, применить план", f"p:force_apply:{plan_id}"),),
                (Button("Пересчитать", f"p:recalculate:{plan_id}"),),
            ]
        try:
            await self.client.edit(
                chat,
                message_id,
                html_heading("Проверка переводов", "\n".join(text)),
                tuple(keyboard),
                kind="waterfall_plan",
                plan_id=plan_id,
                context={"flow": "waterfall_reconcile"},
            )
        except MessageUnchanged:
            pass

    async def callback(
        self, chat: int, message_id: int, action: str, plan_id: int, origin, *, today: date
    ) -> str:
        if origin is None or origin["related_plan_id"] != plan_id:
            raise ValueError("Откройте сообщение Водопада")
        plan, *_ = await self._read(plan_id)
        if action in ("apply", "reconcile", "force_apply"):
            if (
                action in ("reconcile", "force_apply")
                and origin["raw_payload"]["context"]["flow"] != "waterfall_reconcile"
            ):
                raise ValueError("Откройте сверку переводов")
            if await self.fresh_sync(today) is False and action != "force_apply":
                raise ValueError("Не удалось обновить Zenmoney. Повторите применение позже.")
            try:
                await self.waterfall.apply(
                    plan_id,
                    idempotency_key=f"telegram:apply:{plan_id}",
                    reconcile=action == "reconcile",
                    reconcile_if_complete=action == "apply",
                    force=action == "force_apply",
                )
            except PlanReconciliationRequired:
                await self._show_reconciliation(chat, plan_id, message_id)
                return "check"
            await self._finish(chat, message_id, plan)
        elif action == "recalculate":
            try:
                await self.sync(today)
            except SQLAlchemyError:
                raise
            except Exception as error:
                log.warning("telegram_plan_sync_failed", error_type=type(error).__name__)
                raise ValueError("Синхронизация недоступна. Повторите пересчёт позже") from error
            try:
                replacement = await self.waterfall.recalculate(
                    plan_id, idempotency_key=f"telegram:recalculate:{plan_id}"
                )
            except PlanReconciliationRequired:
                await self._show_reconciliation(chat, plan_id, message_id)
                return "check"
            await self.show(chat, replacement, message_id)
        elif action == "check":
            refreshed = await self.fresh_sync(today)
            await self._show_reconciliation(
                chat, plan_id, message_id, sync_failed=refreshed is False
            )
        elif action in ("details", "change"):
            if action == "change":
                heading = "Ответьте строками #номер = сумма"
            else:
                heading = f"Распределение до {short_day(plan['window_end_date'])}"
            await self.client.send(
                chat,
                await self._details(plan_id, heading, editable=action == "change"),
                kind="waterfall_plan",
                plan_id=plan_id,
                context={"flow": action, "original": message_id},
            )
        elif action == "defer":
            key = f"telegram:defer:{plan_id}"
            async with self.db.transaction() as repo:
                await repo.lock_sync()
                if not await existing_action(repo, key):
                    await audit(
                        repo,
                        actor="user",
                        entity_type="allocation_plan",
                        entity_id=plan_id,
                        action="defer_plan",
                        after={"status": "proposed"},
                        key=key,
                    )
        else:
            raise ValueError("Неизвестное действие")
        return action

    async def reply(self, chat: int, text: str, origin) -> bool:
        if origin["raw_payload"].get("context", {}).get("flow") != "change":
            raise ValueError("Нажмите «Изменить» под планом")
        amounts = {}
        for line in text.splitlines():
            raw_id, equals, value = line.partition("=")
            if not equals:
                raise ValueError("Укажите номер и сумму")
            item_id = identifier(raw_id.strip().removeprefix("#"))
            if item_id in amounts:
                raise ValueError("Номер указан дважды")
            amounts[item_id] = decimal_amount(value)
        if not amounts:
            raise ValueError("Укажите хотя бы одну строку")
        plan_id = origin["related_plan_id"]
        key_hash = sha256(repr(sorted(amounts.items())).encode()).hexdigest()
        original_message = origin["raw_payload"]["context"]["original"]
        try:
            updated = await self.waterfall.amend(
                plan_id,
                amounts,
                idempotency_key=f"telegram:amend:{plan_id}:{key_hash}",
            )
        except PlanReconciliationRequired:
            await self._show_reconciliation(chat, plan_id, original_message)
            return False
        await self.show(chat, updated, original_message)
        if self.cleanup:
            await self.client.finish(
                chat,
                origin["telegram_message_id"],
                "✓ Изменения внесены",
                cleanup=True,
                kind="waterfall_plan",
                plan_id=plan_id,
                context={"flow": "change_done"},
            )
        return True
