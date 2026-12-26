import asyncio
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext, suppress
from datetime import UTC, date, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import structlog
from aiogram import Dispatcher
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError
from aiogram.types import CallbackQuery, Message
from sqlalchemy import exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.application.ai_service import AiAnswer
from app.application.ai_tools import MAX_MINOR
from app.application.budget_commands import BudgetCommands
from app.application.budget_service import BudgetReadService, envelope_display_name
from app.application.dashboard_service import DashboardService
from app.application.ledger_store import active_postings, audit, existing_action
from app.application.llm_ports import AiUnavailable
from app.application.month_close_service import MonthNotReady
from app.application.review_service import AlreadyClassifiedError, ReviewService
from app.application.transfer_controller import TransferController
from app.application.waterfall_service import read_cashflow_snapshot
from app.domain.cashflow import bill_occurrences
from app.domain.weekly import DAY, accounting_date, month_key
from app.infrastructure.db.models import (
    ai_interactions,
    audit_log,
    budget_periods,
    envelopes,
    ledger_entries,
    sync_state,
    telegram_chats,
    telegram_messages,
)
from app.infrastructure.llm.codex import codex_token_expires_at
from app.interfaces.telegram.audit import (
    AuditedUpdate,
    AuditMiddleware,
    LoggedTelegram,
    TelegramAudit,
)
from app.interfaces.telegram.formatting import (
    _codex_expiry_action,
    dashboard_card,
    envelopes_card,
    formatted_text,
    html_heading,
    money,
    short_day,
)
from app.interfaces.telegram.months import MonthCloseUI
from app.interfaces.telegram.plans import FreshSync, Sync, WaterfallUI
from app.interfaces.telegram.receipt_revisions import RECEIPT_REVISION_FLOW, ReceiptRevisionUI
from app.interfaces.telegram.reviews import ReviewUI, identifier
from app.interfaces.telegram.transfer_controller import (
    CONTROLLER_FLOW,
    CONTROLLER_SYNC,
    TransferControllerUI,
)
from app.interfaces.telegram.transport import (
    Button,
    MessageGone,
    MessageUnchanged,
    Transport,
)
from app.worker import REVIEW_PREDICTIONS_CHANNEL

log = structlog.get_logger(__name__)
_LATEST_AUDIT_ID = select(func.coalesce(func.max(audit_log.c.id), 0))
_REVIEW_COMPLETIONS = frozenset(
    {
        "expense",
        "refund_to",
        "goal_expense",
        "goal_refund",
        "ignore",
        "income",
        "income_as",
        "income_other",
        "settle",
        "scheduled",
    }
)
COMMANDS = {
    "start": "Открыть бюджет",
    "sync": "Синхронизировать Zenmoney",
    "review": "Разобрать операцию",
    "plan": "Показать текущий план переводов",
    "envelopes": "Где лежат деньги по конвертам и счетам",
    "event": "Добавить разовый расход в календарь",
    "last": "Изменить категорию или отменить своё решение",
    "close_month": "Проверить и закрыть месяц",
    "new": "Начать новый разговор с помощником",
    "help": "Показать справку",
    "clean": "Очистить старые сообщения бота",
}
_EXPLICIT_OPERATION = re.compile(r"(?<!\w)[#№]\s*([1-9][0-9]{0,18})(?!\w)")
_CLASSIFICATION_REQUEST = re.compile(
    r"^\s*это\s|\b(?:половин\w*|категори\w*|разбей\w*|раздели\w*|отнеси\w*)\b"
    r"|\b(?:положи|перенеси)\s+(?:это\s+)?в\s",
    re.IGNORECASE,
)
_READ_QUESTION = re.compile(
    r"^\s*(?:сколько|когда|каки[ейх]|как|можно|могу|покажи|что|если)\b", re.IGNORECASE
)
_CORRECTION_REQUEST = re.compile(
    r"\b(?:ошиб(?:ся|лась|очно)|перепутал[аи]?|неверно|неправильно|не ту|не та|исправ\w*|"
    r"измени\w*|поменя\w*|смени\w*|верни на разбор|отмени\w*|перенеси|перекатегориз\w*)\b",
    re.IGNORECASE,
)
_EVENT_USAGE = "Формат: /event ДД.ММ СУММА Название"


class TelegramApplication:
    def __init__(
        self,
        db,
        transport: Transport,
        *,
        sync: Sync,
        fresh_sync: FreshSync | None = None,
        allowed_user_id: int | None = None,
        reminder_user_id: int | None = None,
        allowed_user_ids: frozenset[int] = frozenset(),
        user_names: dict[int, str] | None = None,
        enrich_after_sync: Callable[[], Awaitable[int]] | None = None,
        assistant=None,
        background_answers: bool = False,
        mini_app_url: str = "",
        timezone: str = "Europe/Moscow",
        cleanup: bool = True,
        group_seconds: int = 120,
        secrets: tuple[str, ...] = (),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.db = db
        self.allowed_user_ids = allowed_user_ids or (
            frozenset({allowed_user_id}) if allowed_user_id is not None else frozenset()
        )
        self.user_names = user_names or {}
        self.sync = sync
        self.enrich_after_sync = enrich_after_sync
        self._enrichment_requested = False
        self._enrichment_task: asyncio.Task[None] | None = None
        self.assistant = assistant
        self.background_answers = background_answers
        self.voices: dict[int, asyncio.Task] = {}
        self.answers: dict[int, asyncio.Task] = {}
        self.mini_app_url = mini_app_url
        self.timezone = timezone
        self.clock = clock
        self.cleanup = cleanup
        self.audit = TelegramAudit(db, secrets)
        self.client = LoggedTelegram(transport, self.audit)
        self.dashboard = DashboardService(db, token_expires_at=codex_token_expires_at)
        self.transfer_controller = TransferController(db)
        self.transfer_alerts = TransferControllerUI(db, self.client)
        self.budget_commands = BudgetCommands(db, self.today)
        self.budget_read = BudgetReadService(db, self.today)
        self.reviews = ReviewUI(db, self.client, cleanup=cleanup)
        self.receipt_revisions = ReceiptRevisionUI(db, self.client, cleanup=cleanup)
        self.plans = WaterfallUI(
            db,
            self.client,
            sync=sync,
            fresh_sync=fresh_sync,
            group_seconds=group_seconds,
            cleanup=cleanup,
        )
        self.months = MonthCloseUI(db, self.client, cleanup=cleanup)
        self.serial = asyncio.Lock()
        self._ai_retries: set[tuple[int, int, str]] = set()
        self.last_displayed = {}
        self.pin_checked_at: dict[int, datetime] = {}
        self.dashboard_requests = {}
        self.reminder_user_id = reminder_user_id
        self.next_bill_check: datetime | None = None

    def dispatcher(self) -> Dispatcher:
        result = Dispatcher(disable_fsm=True)
        result.update.outer_middleware(AuditMiddleware(self.audit, self.allowed_user_ids))
        result.message.register(self.message)
        result.callback_query.register(self.callback)
        return result

    def today(self) -> date:
        return accounting_date(self.clock(), self.timezone)

    def session(self, chat: int):
        return uuid5(NAMESPACE_URL, f"zenmoney-waterfall:telegram:{chat}")

    def _actor(self, user) -> dict:
        if user is None:
            return {}
        return {
            "actor_user_id": user.id,
            "actor_name": self.user_names.get(user.id) or user.first_name,
        }

    async def _register(self, chat: int, name: str | None = None) -> None:
        table = telegram_chats
        name = self.user_names.get(chat) or name
        async with self.db.transaction() as repo:
            command = insert(table).values(chat_id=chat, user_id=chat, display_name=name)
            if name:
                command = command.on_conflict_do_update(
                    index_elements=[table.c.chat_id],
                    set_={"display_name": name, "updated_at": func.now()},
                    where=table.c.display_name.is_distinct_from(name),
                )
            else:
                command = command.on_conflict_do_nothing(index_elements=[table.c.chat_id])
            await repo.session.execute(command)

    async def _chats(self) -> list[int]:
        async with self.db.transaction() as repo:
            return list(
                await repo.session.scalars(
                    select(telegram_chats.c.chat_id)
                    .where(telegram_chats.c.user_id.in_(self.allowed_user_ids))
                    .order_by(telegram_chats.c.chat_id)
                )
            )

    async def refresh_dashboards(self, *, review_queue: bool = False) -> None:
        for chat in await self._chats():
            try:
                if review_queue:
                    await self.reviews.refresh_queue(chat, self.today())
                await self.refresh_dashboard(chat)
            except TelegramAPIError as error:
                log.warning("telegram_chat_refresh_failed", error_type=type(error).__name__)

    async def refresh_dashboard(self, chat: int, *, verify_pin: bool = False) -> None:
        day = self.today()
        if verify_pin:
            await self.plans.fresh_sync(day)
        context = {"kind": "dashboard", "context": {"flow": "dashboard"}}
        async with self.db.transaction() as repo:
            state = await repo.get(sync_state, id=1)
            registration = await repo.get(telegram_chats, chat_id=chat)
            if registration is None:
                return
            message_id = registration["pinned_message_id"]
            sync_marker = state["last_sync_at"] if state else None
            audit_marker = await repo.session.scalar(_LATEST_AUDIT_ID)
            confirmed = (
                select(
                    telegram_messages.c.telegram_message_id,
                    telegram_messages.c.raw_payload["request"].label("request"),
                )
                .where(
                    telegram_messages.c.chat_id == chat,
                    telegram_messages.c.message_type == "dashboard",
                    telegram_messages.c.telegram_message_id.is_not(None),
                    telegram_messages.c.raw_payload["delivery"].astext == "confirmed",
                )
                .order_by(telegram_messages.c.id.desc())
                .limit(1)
            )
            if message_id is not None:
                confirmed = confirmed.where(telegram_messages.c.telegram_message_id == message_id)
            else:
                confirmed = confirmed.where(telegram_messages.c.direction == "outbound")
            cache = self.dashboard_requests.get(chat)
            if cache is None or cache[:2] != (chat, message_id):
                previous = (await repo.session.execute(confirmed)).one_or_none()
                cache = (chat, previous.telegram_message_id, previous.request) if previous else None
        view = await self.dashboard.read(day)
        keyboard = (
            ((Button("План и Календарь", web_app_url=self.mini_app_url),),)
            if self.mini_app_url
            else ()
        )
        if view.needs_balance_check:
            keyboard += ((Button("🔄 Проверить и синхронизировать", CONTROLLER_SYNC),),)
        now = self.clock()
        text = dashboard_card(view, now=now)
        request, _, _ = self.client.presentation(text, keyboard)
        published = message_id or (cache[1] if cache else None)
        if published is not None:
            same_request = cache == (chat, published, request)
            if not same_request:
                try:
                    await self.client.edit(chat, published, text, keyboard, **context)
                except MessageUnchanged:
                    pass
                except MessageGone:
                    published = None
            last_check = self.pin_checked_at.get(chat)
            if published is not None and (
                verify_pin or last_check is None or now - last_check >= timedelta(minutes=15)
            ):
                pinned = await self.client.transport.pinned_message(chat)
                if pinned != published and (verify_pin or pinned is None):
                    try:
                        await self.client.transport.pin(chat, published)
                    except MessageGone:
                        published = None
                self.pin_checked_at[chat] = now
        if published is None:
            published = await self.client.send(chat, text, keyboard, **context)
        if published != message_id:
            await self.client.transport.pin(chat, published)
            self.pin_checked_at[chat] = now
            async with self.db.transaction() as repo:
                await repo.update(
                    telegram_chats,
                    telegram_chats.c.chat_id == chat,
                    pinned_message_id=published,
                    updated_at=func.now(),
                )
        self.dashboard_requests[chat] = (chat, published, request)
        self.last_displayed[chat] = (
            day,
            sync_marker,
            _codex_expiry_action(view.codex_token_expires_at, now),
            audit_marker,
        )

    async def _prompt_close_month(self, chat: int, today: date) -> None:
        previous = month_key(today.replace(day=1) - DAY)
        key = f"telegram:close_month_prompt:{previous}"
        chat_key = f"{key}:{chat}"
        async with self.db.transaction() as repo:
            period = await repo.get(budget_periods, year_month=previous)
            if not period or period["status"] != "open" or await existing_action(repo, chat_key):
                return
            if not await repo.session.scalar(
                select(exists().where(ledger_entries.c.year_month == previous))
            ):
                return
            delivered = await repo.session.scalar(
                select(
                    exists().where(
                        telegram_messages.c.chat_id == chat,
                        telegram_messages.c.raw_payload["delivery"].astext == "confirmed",
                        telegram_messages.c.raw_payload["context"]["reminder"].astext == key,
                    )
                )
            )
        if not delivered:
            try:
                await self.months.show(chat, today, previous, reminder=key)
            except MonthNotReady:
                return
        async with self.db.transaction() as repo:
            if not await existing_action(repo, chat_key):
                await audit(
                    repo,
                    actor="waterfall_engine",
                    entity_type="budget_period",
                    entity_id=previous,
                    action="close_month_prompt",
                    key=chat_key,
                )

    async def _bill_reminder(self, chat: int) -> None:
        now = self.clock().astimezone(ZoneInfo(self.timezone))
        if chat != self.reminder_user_id or (self.next_bill_check and now < self.next_bill_check):
            return
        self.next_bill_check = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        today = now.date()
        key = today.isoformat()
        message = telegram_messages.c
        async with self.db.transaction() as repo:
            prior = (
                await repo.session.execute(
                    select(
                        message.telegram_message_id,
                        message.raw_payload["context"]["bill_day"].astext,
                    ).where(
                        message.chat_id == chat,
                        message.direction == "outbound",
                        message.raw_payload["context"]["bill_day"].astext
                        >= (today - DAY).isoformat(),
                        message.raw_payload["delivery"].astext.in_(("confirmed", "attempted")),
                    )
                )
            ).all()
        for mid, day in prior:
            if mid and day < key and await self.audit.context(chat, mid):
                await self.client.remove(chat, mid, context={"flow": "bill_expired"})
        if not 9 <= now.hour < 22 or any(day == key for _, day in prior):
            return
        async with self.db.transaction() as repo:
            snapshot = await read_cashflow_snapshot(repo, today, days=1)
        due = [
            bill
            for bill in bill_occurrences(snapshot, today)
            if bill.due_on == today and bill.payment_due_minor > 0
        ]
        if not due:
            return
        lines = [f"Сегодня, {today:%d.%m}, срок оплаты:"]
        for bill in due:
            name = envelope_display_name(bill.envelope.slug, bill.envelope.name)
            lines.append(f"• {name} — {money(bill.payment_due_minor)}")
        lines.append(
            "Если уже оплатили, дождитесь синхронизации. Кнопка только убирает напоминание."
        )
        await self.client.send(
            chat,
            "\n".join(lines),
            ((Button("Понятно", "bill:ack"),),),
            context={"flow": "bill_reminder", "bill_day": key},
        )

    async def dispatch_pending(self) -> None:
        async with self.serial:
            chats = await self._chats()
            if not chats:
                return
            async with self.db.transaction() as repo:
                state = await repo.get(sync_state, id=1)
                audit_marker = await repo.session.scalar(_LATEST_AUDIT_ID)
            issues = await self.plans.propose_due(self.clock())
            alerts = await self.transfer_controller.alerts(self.today())
            read_expiry = self.dashboard.token_expires_at
            expiry = _codex_expiry_action(read_expiry() if read_expiry else None, self.clock())
            marker = (self.today(), state["last_sync_at"] if state else None, expiry, audit_marker)
            for chat in chats:
                try:
                    await self._dispatch_chat(chat, issues, alerts, marker)
                    await self._bill_reminder(chat)
                except TelegramAPIError as error:
                    log.warning("telegram_chat_dispatch_failed", error_type=type(error).__name__)

    async def _dispatch_chat(self, chat: int, issues, alerts, marker) -> None:
        today = self.today()
        await self._prompt_close_month(chat, today)
        changed = await self.reviews.refresh_queue(chat, today)
        changed |= await self.receipt_revisions.publish(chat)
        changed |= await self.transfer_alerts.publish(chat, alerts)
        for raw_id, count in issues:
            await self.client.send(
                chat,
                f"План не рассчитан · операций {count}",
                kind="review_card",
                raw_tx_id=raw_id,
                context={"flow": "proposal_issue"},
            )
        for plan_id in await self.plans.unsent(chat):
            await self.plans.show(chat, plan_id)
            changed = True
        checked = self.pin_checked_at.get(chat)
        if (
            changed
            or self.last_displayed.get(chat) != marker
            or checked is None
            or self.clock() - checked >= timedelta(minutes=15)
        ):
            await self.refresh_dashboard(chat)

    async def loop(self, stop: asyncio.Event) -> None:
        delay = 3
        while not stop.is_set():
            try:
                await self.dispatch_pending()
                delay = 3
            except Exception as error:  # noqa: BLE001
                log.warning("telegram_dispatch_failed", error_type=type(error).__name__)
                delay = min(60, delay * 2)
            try:
                await asyncio.wait_for(stop.wait(), delay)
            except TimeoutError:
                pass

    async def listen_review_predictions(self) -> None:
        while True:
            updated = asyncio.Event()

            def wake(*_, updated=updated):
                updated.set()

            try:
                async with self.db.engine.connect() as connection:
                    raw = await connection.get_raw_connection()
                    driver = raw.driver_connection
                    await driver.add_listener(REVIEW_PREDICTIONS_CHANNEL, wake)
                    driver.add_termination_listener(wake)
                    try:
                        while not driver.is_closed():
                            await updated.wait()
                            updated.clear()
                            if not driver.is_closed():
                                async with self.serial:
                                    await self.refresh_dashboards(review_queue=True)
                    finally:
                        if not driver.is_closed():
                            driver.remove_termination_listener(wake)
                            await driver.remove_listener(REVIEW_PREDICTIONS_CHANNEL, wake)
            except Exception as error:  # noqa: BLE001
                log.warning("telegram_review_listener_failed", error_type=type(error).__name__)
            await asyncio.sleep(3)

    @asynccontextmanager
    async def _typing(self, chat: int):
        async def repeat():
            while True:
                await self.client.transport.typing(chat)
                await asyncio.sleep(4)

        indicator = asyncio.create_task(repeat())
        try:
            await asyncio.sleep(0)
            yield
        finally:
            indicator.cancel()
            with suppress(asyncio.CancelledError):
                await indicator

    async def _sync(self, chat: int) -> None:
        try:
            async with self._typing(chat):
                await self.sync(self.today())
        except SQLAlchemyError:
            raise
        except Exception as error:  # noqa: BLE001
            log.warning("telegram_sync_failed", error_type=type(error).__name__)
            await self.client.send(chat, "Синхронизация недоступна")
        else:
            await self._refresh_controller_alerts()
            await self.refresh_dashboards(review_queue=True)
            if self.enrich_after_sync is not None:
                self._enrichment_requested = True
                if self._enrichment_task is None or self._enrichment_task.done():
                    self._enrichment_task = asyncio.create_task(self._run_enrichment())

    async def _refresh_controller_alerts(self) -> None:
        alerts = await self.transfer_controller.alerts(self.today())
        for chat in await self._chats():
            try:
                await self.transfer_alerts.publish(chat, alerts)
            except TelegramAPIError as error:
                log.warning("telegram_controller_delivery_failed", error_type=type(error).__name__)

    async def _verify_after_review(self) -> None:
        await self.transfer_controller.verify(self.today())
        await self._refresh_controller_alerts()

    async def _remove_user_reply(self, chat: int, message_id: int) -> None:
        try:
            await self.client.remove(chat, message_id, context={"flow": "completed_user_reply"})
        except TelegramAPIError as error:
            log.warning("telegram_user_reply_cleanup_failed", error_type=type(error).__name__)

    async def _remove_assistant_request(self, chat: int, interaction_id: int) -> None:
        messages = telegram_messages.c
        interaction = ai_interactions.c
        async with self.db.transaction() as repo:
            message_id = await repo.session.scalar(
                select(messages.telegram_message_id)
                .join(ai_interactions, interaction.telegram_message_id == messages.id)
                .where(
                    interaction.id == interaction_id,
                    interaction.session_id == self.session(chat),
                    messages.chat_id == chat,
                    messages.direction == "inbound",
                )
            )
        if message_id is not None:
            await self._remove_user_reply(chat, message_id)

    async def _link_review_clarification(
        self, chat: int, inbound_id: int | None, raw_id: int
    ) -> None:
        if inbound_id is None or not self.cleanup:
            return
        message = telegram_messages.c
        async with self.db.transaction() as repo:
            current = await repo.get(telegram_messages, id=inbound_id, chat_id=chat)
            if current is None:
                return
            previous_id = await repo.session.scalar(
                select(message.id)
                .where(
                    message.chat_id == chat,
                    message.direction == "inbound",
                    message.id < inbound_id,
                    message.created_at >= current["created_at"] - timedelta(minutes=5),
                )
                .order_by(message.id.desc())
                .limit(1)
            )
            if previous_id is None:
                return
            clarification = await repo.session.scalar(
                select(message.id).where(
                    message.chat_id == chat,
                    message.id.between(previous_id + 1, inbound_id - 1),
                    message.related_raw_tx_id.is_(None),
                    message.raw_payload["delivery"].astext == "confirmed",
                    message.raw_payload["context"]["flow"].astext == "review_clarification",
                    message.raw_payload["context"]["request_id"].astext == str(previous_id),
                )
            )
            if clarification is not None:
                await repo.update(
                    telegram_messages,
                    message.id.in_((previous_id, clarification)),
                    message.related_raw_tx_id.is_(None),
                    related_raw_tx_id=raw_id,
                )

    async def _remove_review_replies(
        self, chat: int, raw_id: int, *, keep_request: int | None
    ) -> None:
        message = telegram_messages.c
        removed = telegram_messages.alias("removed_reply").c
        async with self.db.transaction() as repo:
            recipients = list(
                await repo.session.scalars(
                    select(message.telegram_message_id)
                    .distinct()
                    .where(
                        message.chat_id == chat,
                        message.related_raw_tx_id == raw_id,
                        message.telegram_message_id.is_not(None),
                        message.id.is_distinct_from(keep_request),
                        message.created_at >= func.now() - timedelta(hours=48),
                        or_(
                            (message.direction == "inbound")
                            & ~func.coalesce(message.text_content, "").startswith("/"),
                            message.raw_payload["context"]["flow"].astext == "review_clarification",
                        ),
                        ~exists(
                            select(removed.id).where(
                                removed.chat_id == chat,
                                removed.telegram_message_id == message.telegram_message_id,
                                removed.raw_payload["delivery"].astext == "removed",
                            )
                        ),
                    )
                )
            )
        for message_id in recipients:
            await self._remove_user_reply(chat, message_id)

    async def _controller_callback(self, action: str, alert_id: int | None) -> str:
        today = self.today()
        if action in ("sync", "check"):
            try:
                await self.sync(today)
            except SQLAlchemyError:
                raise
            except Exception as error:  # noqa: BLE001
                log.warning("telegram_controller_sync_failed", error_type=type(error).__name__)
                return "Синхронизация недоступна. Попробуйте позже"
            await self.transfer_controller.verify(today)
            toast = "✓ Сверка обновлена"
        else:
            assert alert_id is not None
            if action == "accept":
                await self.transfer_controller.accept(alert_id, today)
                toast = "✓ Бюджет скорректирован"
            elif action == "settle":
                await self.transfer_controller.settle(alert_id, today)
                toast = "✓ Возмещение зачтено"
            elif action == "hide":
                await self.transfer_controller.hide(alert_id, today)
                toast = "Проверка перевода продолжится"
            else:
                await self.transfer_controller.dismiss(alert_id, today)
                toast = "✓ Уведомление скрыто"
        await self._refresh_controller_alerts()
        await self.refresh_dashboards(review_queue=True)
        return toast

    async def _run_enrichment(self) -> None:
        assert self.enrich_after_sync is not None
        while self._enrichment_requested:
            self._enrichment_requested = False
            try:
                if await self.enrich_after_sync():
                    async with self.serial:
                        await self.refresh_dashboards(review_queue=True)
            except Exception as error:  # noqa: BLE001
                log.warning("telegram_sync_enrichment_failed", error_type=type(error).__name__)

    async def stop_enrichment(self) -> None:
        tasks = [*self.answers.values(), *self.voices.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.answers.clear()
        self.voices.clear()
        self._enrichment_requested = False
        if self._enrichment_task is not None:
            self._enrichment_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._enrichment_task

    async def _classification_subject(
        self, chat: int, content: str, audited: AuditedUpdate
    ) -> tuple[int | None, int | None]:
        if (origin := audited.context) and origin["related_raw_tx_id"] is not None:
            return origin["related_raw_tx_id"], origin["telegram_message_id"]
        explicit = _EXPLICIT_OPERATION.search(content)
        classification_request = _CLASSIFICATION_REQUEST.search(content)
        if not explicit and (
            _READ_QUESTION.match(content)
            or (
                not classification_request
                and (origin is not None or content.rstrip().endswith("?"))
            )
        ):
            return None, None
        subject = await self.reviews.pending_subject(
            chat, identifier(explicit[1]) if explicit else None
        )
        if subject is None:
            if explicit:
                raise ValueError("Операция не ожидает разбора")
            return None, None
        raw_id, message_id = subject
        if audited.inbound_id is not None:
            async with self.db.transaction() as repo:
                await repo.update(
                    telegram_messages,
                    telegram_messages.c.id == audited.inbound_id,
                    related_raw_tx_id=raw_id,
                )
        return raw_id, message_id

    async def _assistant_reply(
        self,
        chat: int,
        content: str,
        audited: AuditedUpdate,
        *,
        require_split: bool = False,
    ) -> None:
        if self.assistant is None:
            await self.client.send(chat, "Помощник не настроен", kind="ai_reply")
            return
        raw_tx_id, original_message = await self._classification_subject(chat, content, audited)
        if (
            raw_tx_id is None
            and _CLASSIFICATION_REQUEST.search(content)
            and not _READ_QUESTION.match(content)
        ):
            await self.client.send(
                chat,
                "Ответьте на нужную карточку",
                kind="ai_reply",
                context={"flow": "review_clarification", "request_id": audited.inbound_id},
            )
            return
        if raw_tx_id is not None and (
            audited.context is not None or _EXPLICIT_OPERATION.search(content)
        ):
            await self._link_review_clarification(chat, audited.inbound_id, raw_tx_id)

        async def respond():
            async with self._typing(chat):
                answer = await self.assistant.answer(
                    content,
                    session_id=self.session(chat),
                    telegram_message_id=audited.inbound_id,
                    reply_raw_tx_id=raw_tx_id,
                    require_split=require_split,
                    today=self.today(),
                )
            async with self.serial if self.background_answers else nullcontext():
                await self._show_assistant_answer(
                    chat,
                    answer,
                    raw_tx_id=raw_tx_id,
                    original=original_message,
                    require_pending=not (
                        audited.context
                        and audited.context["raw_payload"].get("context", {}).get("reassign")
                    ),
                )

        await self._run_or_queue_answer(chat, respond)

    async def _run_or_queue_answer(self, chat: int, respond: Callable[[], Awaitable[None]]) -> None:
        if not self.background_answers:
            await respond()
            return
        if chat in self.answers:
            await self.client.send(
                chat, "Ещё готовлю ответ. Команды доступны, вопрос повторите позже."
            )
            return

        async def run_answer():
            try:
                await respond()
            except Exception as error:  # noqa: BLE001
                log.warning("telegram_answer_failed", error_type=type(error).__name__)
                with suppress(Exception):
                    await self.client.send(chat, "Не удалось получить ответ. Повторите вопрос.")
            finally:
                self.answers.pop(chat, None)

        self.answers[chat] = asyncio.create_task(run_answer())

    async def _show_assistant_answer(
        self,
        chat: int,
        answer: AiAnswer,
        *,
        raw_tx_id: int | None,
        original: int | None,
        require_pending: bool,
        replace_message: int | None = None,
    ) -> None:
        text = [answer.text]
        keyboard = []
        advertised = []
        if answer.retryable:
            keyboard.append((Button("↻ Повторить", f"ai:retry:{answer.interaction_id}"),))
        for draft in answer.drafts:
            data = draft.data
            if draft.kind == "goal":
                text.extend(
                    (
                        "",
                        "Разовая цель",
                        f"{data['name']} · {money(data['amount_minor'])}",
                        data["target_month"],
                    )
                )
                label = "✓ Создать цель"
            elif draft.kind == "scheduled_expense":
                when = short_day(date.fromisoformat(data["date"]))
                text.extend(
                    (
                        "",
                        "Разовый расход",
                        f"{data['name']} · {money(data['amount_minor'])} · {when}",
                    )
                )
                label = "✓ Добавить в календарь"
            else:
                text.extend(("", "Куда записать операцию"))
                text.extend(
                    f"{part['name']} · {money(part['amount_minor'])}" for part in data["parts"]
                )
                label = "✓ Подтвердить категорию"
            encoded = f"a:{draft.interaction_id}:{draft.index}"
            keyboard.append((Button(label, encoded),))
            advertised.append({"callback": encoded, "kind": draft.kind})
        delivery = {
            "kind": "ai_reply",
            "raw_tx_id": raw_tx_id,
            "context": {
                "flow": "ai_error" if answer.retryable else "ai_answer",
                "drafts": advertised,
                "original": original,
                "require_pending": require_pending,
            },
        }
        if (
            raw_tx_id
            and require_pending
            and len(answer.drafts) == 1
            and answer.drafts[0].kind == "classification"
        ):
            proposal = answer.drafts[0].data
            parts = proposal.get("parts", [])
            if (
                len(parts) == 1
                and proposal.get("action") == "expense"
                and proposal.get("raw_tx_id") == raw_tx_id
            ):
                row, items, *_, revision = await self.reviews._read(raw_tx_id)
                if (
                    row["updated_at"].isoformat() == proposal.get("revision")
                    and row["outcome_minor"] == parts[0]["amount_minor"]
                ):
                    offer = await self.reviews.purchase_offer(
                        row, items, revision, parts[0].get("envelope_id"), self.today()
                    )
                    if offer:
                        body, keyboard, ctx = offer
                        text = [answer.text, "", body]
                        delivery = {"kind": "review_card", "raw_tx_id": raw_tx_id, "context": ctx}
        if replace_message is not None and not answer.retryable:
            try:
                removed = await self.client.remove(
                    chat, replace_message, kind="ai_reply", context={"flow": "ai_error"}
                )
            except TelegramAPIError as error:
                log.warning("telegram_ai_error_cleanup_failed", error_type=type(error).__name__)
            else:
                if removed:
                    replace_message = None
        if replace_message is None:
            await self.client.send(chat, "\n".join(text), tuple(keyboard), **delivery)
        else:
            await self.client.edit(
                chat, replace_message, "\n".join(text), tuple(keyboard), **delivery
            )

    async def _chat_cards(self, chat: int):
        messages = telegram_messages
        async with self.db.transaction() as repo:
            return (
                (
                    await repo.session.execute(
                        select(messages)
                        .where(
                            messages.c.chat_id == chat,
                            messages.c.telegram_message_id.is_not(None),
                            messages.c.direction.in_(("outbound", "edited")),
                            messages.c.raw_payload["delivery"].astext.in_(("confirmed", "removed")),
                        )
                        .distinct(messages.c.telegram_message_id)
                        .order_by(messages.c.telegram_message_id, messages.c.id.desc())
                    )
                )
                .mappings()
                .all()
            )

    async def _clean(self, chat: int) -> None:
        active = await self.reviews.active_review(chat)
        keep = active["telegram_message_id"] if active else None
        pinned = await self.client.transport.pinned_message(chat)
        async with self.db.transaction() as repo:
            registration = await repo.get(telegram_chats, chat_id=chat)
        protected = {keep, pinned, registration["pinned_message_id"] if registration else None}
        terminal = {
            "month_closed",
            "waterfall_done",
            "review_done",
            "ai_done",
            "command_sync",
            "controller_sync",
            "command_help",
            "command_last",
            "command_plan",
            "command_envelopes",
            "command_event",
            "command_clean",
            "transfer_controller_closed",
            "last",
        }
        cleaned, unavailable = 0, 0
        for row in await self._chat_cards(chat):
            payload = row["raw_payload"]
            context = payload.get("context", {})
            flow = context.get("flow")
            message_id = row["telegram_message_id"]
            if (
                message_id in protected
                or row["message_type"] == "dashboard"
                or payload["delivery"] == "removed"
                or payload.get("removed")
            ):
                continue
            text = row["text_content"] or ""
            old_command = text.startswith(
                (
                    "Синхронизация завершена:",
                    "Справка\n",
                    "Последние операции\n",
                    "Последние разобранные операции\n",
                    "Синхронизация недоступна",
                    "✓ Закрыт месяц ",
                    "✓ Разобрано · ",
                )
            )
            duplicate = flow == "review" and not context.get("reassign")
            if flow not in terminal and not old_command and not duplicate:
                continue
            if await self.client.remove(
                chat,
                message_id,
                kind=row["message_type"],
                raw_tx_id=row["related_raw_tx_id"],
                plan_id=row["related_plan_id"],
                context={"flow": "command_clean"},
            ):
                cleaned += 1
            else:
                unavailable += 1
        if unavailable:
            await self.client.send(
                chat,
                f"Удалено: {cleaned}. Осталось: {unavailable}. "
                "Сообщения старше 48 часов Telegram разрешает удалять только вручную.",
                context={"flow": "command_clean"},
            )

    async def _notify_fund_deficits(self, chat: int, raw_id: int) -> None:
        async with self.db.transaction() as repo:
            postings = await active_postings(repo, raw_id)
            expenses = {
                row["envelope_id"]
                for row in postings
                if row["entry_type"] == "expense" and row["envelope_id"] is not None
            }
            if not expenses:
                return
            funds = await repo.rows(
                envelopes,
                envelopes.c.id.in_(expenses),
                envelopes.c.layer == "sinking_fund",
                envelopes.c.is_active.is_(True),
                order_by=(envelopes.c.id,),
            )
        for fund in funds:
            target = fund["id"]
            options = await self.budget_commands.reallocation_options(target)
            deficit = options["deficit_minor"]
            if not deficit:
                continue
            refund = sum(
                row["amount_minor"]
                for row in postings
                if row["envelope_id"] == target and row["entry_type"] == "reimbursement_accrued"
            )
            notice = f"✓ {fund['name']} · дефицит {money(deficit)}"
            if refund:
                notice += f"\nК возврату на карту по операции: {money(refund)}"
            notice += "\nДефицит учтётся в ближайшем Водопаде."
            donor = next(
                (row for row in options["sources"] if row["available_minor"] >= deficit),
                options["sources"][0] if options["sources"] else None,
            )
            offer = {"target": target}
            keyboard = []
            if donor:
                amount = min(deficit, donor["available_minor"])
                offer.update(kind=donor["kind"], source=donor["id"], amount=amount)
                notice += f"\nМожно покрыть из «{donor['name']}»."
                keyboard.append((Button(f"Покрыть {money(amount)}", "fund:cover"),))
            keyboard.append((Button("Оставить до дохода", "fund:dismiss"),))
            await self.client.send(
                chat,
                notice,
                tuple(keyboard),
                raw_tx_id=raw_id,
                context={"flow": "fund_deficit", **offer},
            )

    async def _finish_other_chats(
        self,
        chat: int,
        *,
        plan_id=None,
        month=None,
        revision_id=None,
        raw_id=None,
        keep=None,
        keep_request=None,
    ):
        for other in await self._chats():
            try:
                if raw_id is not None:
                    if self.cleanup:
                        await self._remove_review_replies(
                            other, raw_id, keep_request=keep_request if other == chat else None
                        )
                        await self.reviews.hide_review_cards(
                            other, raw_id, keep=keep if chat == other else None, keep_queue=True
                        )
                    continue
                if other == chat:
                    continue
                if plan_id is not None:
                    await self.plans.finish_shared(other, plan_id)
                    continue
                for row in await self._chat_cards(other):
                    payload = row["raw_payload"]
                    if payload["delivery"] != "confirmed":
                        continue
                    context = payload.get("context", {})
                    flow = context.get("flow")
                    if (
                        month is not None
                        and flow == "month_close"
                        and context.get("month") == month
                    ):
                        await self.client.finish(
                            other,
                            row["telegram_message_id"],
                            f"✓ Закрыт месяц {month}",
                            cleanup=self.cleanup,
                            context={"flow": "month_closed", "month": month},
                        )
                    if (
                        revision_id is not None
                        and flow == RECEIPT_REVISION_FLOW
                        and context.get("revision_id") == revision_id
                    ):
                        await self.client.finish(
                            other,
                            row["telegram_message_id"],
                            "✓ Расхождение просмотрено",
                            cleanup=self.cleanup,
                            kind="review_card",
                            context={"flow": "revision_done"},
                        )
            except TelegramAPIError as error:
                log.warning("telegram_chat_cleanup_failed", error_type=type(error).__name__)

    async def _voice_content(self, message: Message, audited: AuditedUpdate) -> str:
        chat = message.chat.id
        voice = message.voice
        if self.assistant is None or self.assistant.stt is None:
            await self.client.send(
                chat,
                "Голосовые не настроены. Напишите текстом или откройте /last для изменения категории.",
            )
            return ""
        if voice.duration > 60 or (voice.file_size or 0) > 8_000_000:
            await self.client.send(chat, "Запишите до 1 минуты и 8 МБ или напишите текстом.")
            return ""
        async with self._typing(chat):
            for attempt in range(2):
                try:
                    async with asyncio.timeout(25):
                        audio = await self.client.transport.download(voice.file_id)
                    break
                except (TelegramNetworkError, TimeoutError, OSError):
                    if not attempt:
                        await asyncio.sleep(0.5)
            else:
                await self.client.send(
                    chat,
                    "Telegram не отдал запись. Отправьте ещё раз или напишите текстом. Для смены категории — /last.",
                )
                return ""
            try:
                content = await self.assistant.transcribe(
                    audio,
                    "telegram.ogg",
                    session_id=self.session(chat),
                    telegram_message_id=audited.inbound_id,
                )
            except AiUnavailable:
                await self.client.send(
                    chat,
                    "Не удалось разобрать голосовое. Повторите короче или напишите текстом. Для смены категории — /last.",
                )
                return ""
        await self.audit.transcript(audited.inbound_id, content)
        return content

    async def _message(self, message: Message, audited: AuditedUpdate, content: str) -> None:
        chat = message.chat.id
        if message.pinned_message is not None:
            if self.cleanup:
                await self.client.remove(chat, message.message_id, context={"flow": "pin_notice"})
            return
        actor = self._actor(message.from_user)
        await self._register(chat, actor.get("actor_name"))
        if (
            not audited.context
            and not content.startswith("/")
            and (
                _CORRECTION_REQUEST.search(content)
                or re.search(
                    r"не на .{1,60}[, ]+а на |не в .{1,60}[, ]+а в ", content, re.IGNORECASE
                )
            )
            and re.search(
                r"категор|покупк|перевод|операци|расход|последн|разбор|конверт",
                content,
                re.IGNORECASE,
            )
        ):
            await self.reviews.show_last(chat, include_actor=len(self.allowed_user_ids) > 1)
            return
        command, *args = content.split(maxsplit=1)
        command = command.split("@", 1)[0]
        if command in ("/start", "/dashboard"):
            await self.refresh_dashboard(chat, verify_pin=True)
            return
        if command == "/clean":
            await self._clean(chat)
            return
        if command == "/help":
            lines = [f"/{name} · {description}" for name, description in COMMANDS.items()]
            lines.extend(
                ("", _EVENT_USAGE, "Задавайте вопросы ИИ и отвечайте текстом на карточки операций.")
            )
            await self.client.send(
                chat, html_heading("Справка", "\n".join(lines)), context={"flow": "command_help"}
            )
            return
        if command == "/new":
            key = f"telegram:reset_session:{audited.inbound_id}"
            async with self.db.transaction() as repo:
                if not await existing_action(repo, key):
                    await audit(
                        repo,
                        actor="user",
                        entity_type="ai_session",
                        entity_id=self.session(chat),
                        action="reset_session",
                        key=key,
                    )
            await self.client.send(chat, "Новый диалог")
            return
        if command == "/last":
            await self.reviews.show_last(chat, include_actor=len(self.allowed_user_ids) > 1)
            return
        if command == "/sync":
            await self._sync(chat)
            return
        if command == "/plan":
            await self.plans.show_latest(chat, self.today())
            return
        if command == "/envelopes":
            await self.client.send(
                chat,
                envelopes_card(await self.budget_read.plan()),
                context={"flow": "command_envelopes"},
            )
            return
        if command == "/event":
            name, when, amount = _event_arguments(args[0] if args else "", self.today())
            await self.budget_commands.create_expense(
                name, when, amount, key=f"telegram:event:{audited.inbound_id}"
            )
            await self.client.send(
                chat,
                html_heading(
                    "Добавлено в календарь", f"{name} · {money(amount)} · {short_day(when)}"
                ),
                context={"flow": "command_event"},
            )
            return
        if command == "/close_month":
            await self.months.show(chat, self.today(), args[0] if args else None)
            return
        if command == "/review":
            if args:
                await self.reviews.show(
                    chat, identifier(args[0].lstrip("#№").strip()), self.today(), reassign=True
                )
            elif await self.reviews.newest() is None:
                await self.client.send(chat, "Разбор завершён")
                await self.reviews.refresh_queue(chat, self.today(), reset=True)
            else:
                await self.reviews.refresh_queue(chat, self.today(), reset=True)
            return
        if command == "/reimburse":
            if not args:
                await self.client.send(chat, "Укажите номер перевода")
            else:
                await self.reviews.show_settlement(chat, identifier(args[0]), self.today())
            return
        origin = audited.context
        if (
            not content.startswith("/")
            and not _EXPLICIT_OPERATION.search(content)
            and not _READ_QUESTION.match(content)
            and not content.endswith("?")
        ):
            implicit = not origin and not message.reply_to_message
            split = origin
            if implicit and re.search(
                r"\d|остат|осталь|раздел|разбе|разби", content, re.IGNORECASE
            ):
                split = await self.reviews.active_review(chat)
                if split and audited.inbound_id and split["id"] >= audited.inbound_id:
                    split = None
            if split and split["raw_payload"].get("context", {}).get("flow") == "split":
                natural = (
                    bool(re.search(r"осталь|остат|\d", content, re.IGNORECASE))
                    and "=" not in content
                    and not re.match(r"распредели|раздели|разбей", content, re.IGNORECASE)
                )
                if (implicit or natural) and await self.reviews.split_message(
                    chat, content, split, implicit=implicit
                ):
                    raw_id = split["related_raw_tx_id"]
                    if implicit and audited.inbound_id:
                        async with self.db.transaction() as repo:
                            await repo.update(
                                telegram_messages,
                                telegram_messages.c.id == audited.inbound_id,
                                telegram_messages.c.chat_id == chat,
                                related_raw_tx_id=raw_id,
                            )
                    if self.cleanup:
                        await self._remove_user_reply(chat, message.message_id)
                    return
        if origin and origin["raw_payload"].get("context", {}).get("flow") == RECEIPT_REVISION_FLOW:
            await self.client.send(chat, "Используйте кнопку «Просмотрено»")
            return
        if origin and origin["related_plan_id"] is not None:
            changed = await self.plans.reply(chat, content, origin)
            if changed and self.cleanup:
                await self._remove_user_reply(chat, message.message_id)
            return
        if (
            origin
            and origin["message_type"] == "review_card"
            and origin["related_raw_tx_id"] is not None
        ):
            raw_id = origin["related_raw_tx_id"]
            before = await self.reviews.reimbursement_effect(raw_id)
            result = await self.reviews.reply(
                chat,
                content,
                origin,
                self.assistant,
                self.today(),
                **actor,
            )
            if result == "daily_offer":
                if self.cleanup:
                    await self._remove_user_reply(chat, message.message_id)
                return
            if result == "confirmed":
                await self._link_review_clarification(chat, audited.inbound_id, raw_id)
                await self._finish_other_chats(chat, raw_id=raw_id)
                await self._verify_after_review()
                confirmation = await self.reviews.reimbursement_confirmation(raw_id, before, "")
                if confirmation:
                    await self.client.send(
                        chat, f"Записано{confirmation}", context={"flow": "review_done"}
                    )
                await self._notify_fund_deficits(chat, raw_id)
                await self.refresh_dashboards(review_queue=True)
                return
            if origin["raw_payload"].get("context", {}).get("flow") == "split":
                await self._assistant_reply(chat, content, audited, require_split=True)
                return
        await self._assistant_reply(chat, content, audited)

    async def message(self, message: Message, audited: AuditedUpdate) -> None:
        chat = message.chat.id
        if message.voice and self.background_answers:
            if chat in self.voices:
                await self.client.send(
                    chat, "Ещё распознаю предыдущее голосовое. Повторите второе чуть позже."
                )
                return

            async def recognize():
                try:
                    await self._process_message(message, audited)
                except Exception as error:  # noqa: BLE001
                    log.warning("telegram_voice_failed", error_type=type(error).__name__)
                    with suppress(TelegramAPIError):
                        await self.client.send(
                            chat,
                            "Не удалось обработать голосовое. Проверьте /last или напишите текстом.",
                        )
                finally:
                    self.voices.pop(chat, None)

            self.voices[chat] = asyncio.create_task(recognize())
            return
        await self._process_message(message, audited)

    async def _process_message(self, message: Message, audited: AuditedUpdate) -> None:
        content = (
            await self._voice_content(message, audited)
            if message.voice
            else self.audit.redact(message.text or "").strip()
        )
        if not content and not message.pinned_message:
            return
        async with self.serial:
            try:
                await self._message(message, audited, content)
            except AlreadyClassifiedError as error:
                await self.client.send(
                    message.chat.id, _safe_error(error), context={"flow": "review_done"}
                )
                await self.refresh_dashboards(review_queue=True)
            except ValueError as error:
                raw_id = audited.context["related_raw_tx_id"] if audited.context else None
                await self.client.send(
                    message.chat.id,
                    _safe_error(error),
                    raw_tx_id=raw_id,
                    context={"flow": "review_clarification"} if raw_id is not None else None,
                )
            except SQLAlchemyError:
                raise
            except Exception as error:  # noqa: BLE001
                log.warning("telegram_message_failed", error_type=type(error).__name__)
                await self.client.send(message.chat.id, "Действие временно недоступно")

    async def _callback(self, event) -> tuple[str, str]:
        chat = event.message.chat.id
        message_id = event.message.message_id
        data = event.data or ""
        actor = self._actor(event.from_user)
        await self._register(chat, actor.get("actor_name"))
        chunks = data.split(":")
        source = await self.audit.context(chat, message_id)
        keyboard = source["raw_payload"].get("request", {}).get("keyboard", []) if source else []
        if not any(item["callback"] == data for row in keyboard for item in row):
            if len(chunks) == 5 and chunks[0] == "r":
                previous = await self.audit.previous_keyboard(chat, message_id, data)
                if previous and not previous["raw_payload"].get("context", {}).get("reassign"):
                    raw_id = previous["related_raw_tx_id"]
                    if raw_id and (
                        resolved := await ReviewService(self.db).already_classified(raw_id)
                    ):
                        raise resolved
            raise ValueError("Кнопка устарела")
        if data == "d:refresh":
            await self.refresh_dashboard(chat)
            return "refresh", ""
        toast = ""
        match chunks:
            case ["bill", "ack"]:
                if source["raw_payload"]["context"].get("flow") != "bill_reminder":
                    raise ValueError("Кнопка устарела")
                removed = await self.client.remove(chat, message_id, context={"flow": "bill_ack"})
                return "bill_ack", "" if removed else "Telegram не разрешил удалить сообщение"
            case ["ctrl", "sync"]:
                if source["raw_payload"]["context"].get("flow") != "dashboard":
                    raise ValueError("Кнопка устарела")
                await self._answer_callback(event.id, "Синхронизирую с Zenmoney…")
                status = await self._controller_callback("sync", None)
                return "controller_sync", status
            case ["ctrl", "check" | "accept" | "settle" | "hide" | "dismiss" as action, alert]:
                alert_id = identifier(alert)
                context = source["raw_payload"]["context"]
                if context.get("flow") != CONTROLLER_FLOW or context.get("alert_id") != alert_id:
                    raise ValueError("Кнопка устарела")
                return "controller_" + action, await self._controller_callback(action, alert_id)
            case ["undo", raw, decision]:
                await self.reviews.review.undo_last(
                    identifier(raw), identifier(decision), event.from_user.id
                )
                await self.refresh_dashboards(review_queue=True)
                return "undo_review", "Операция возвращена на разбор"
            case ["last", raw]:
                await self.reviews.show(chat, identifier(raw), self.today(), reassign=True)
                result = "last"
            case ["r", action, raw, revision, argument]:
                raw_id = identifier(raw)
                arg = identifier(argument) if argument != "0" else None
                version = source["raw_payload"]["context"].get("revision", 0)
                if revision != str(version):
                    raise ValueError("Операция обновилась. Откройте её")
                before = (
                    await self.reviews.reimbursement_effect(raw_id)
                    if action in _REVIEW_COMPLETIONS
                    else 0
                )
                result, toast = await self.reviews.callback(
                    chat,
                    message_id,
                    action,
                    raw_id,
                    arg,
                    source,
                    self.today(),
                    **actor,
                )
                if result in _REVIEW_COMPLETIONS:
                    await self._finish_other_chats(chat, raw_id=raw_id)
                    await self._verify_after_review()
                    caption = toast
                    if toast and result in (
                        "expense",
                        "goal_expense",
                        "scheduled",
                        "refund_to",
                        "goal_refund",
                    ):
                        caption = f"Записано · {toast.removeprefix('✓ ')}"
                    confirmation = await self.reviews.reimbursement_confirmation(
                        raw_id, before, caption
                    )
                    if confirmation != caption:
                        toast = confirmation
                    if result == "expense":
                        await self._notify_fund_deficits(chat, raw_id)
            case ["fund", "cover" | "dismiss" as action]:
                offer = source["raw_payload"]["context"]
                if offer.get("flow") != "fund_deficit":
                    raise ValueError("Предложение устарело")
                if action == "cover":
                    amount = await self.budget_commands.reallocate(
                        offer["target"],
                        offer["kind"],
                        offer["source"],
                        offer["amount"],
                        request_key=f"telegram:fund:{chat}:{message_id}",
                    )
                    toast = f"✓ Покрыто {money(amount)}"
                else:
                    toast = "Оставлено до дохода"
                await self.client.remove(
                    chat, message_id, raw_tx_id=source["related_raw_tx_id"], context=offer
                )
                result = "fund_" + action
            case ["p", action, plan]:
                result = await self.plans.callback(
                    chat, message_id, action, identifier(plan), source, today=self.today()
                )
                if result in ("apply", "reconcile", "force_apply"):
                    await self._finish_other_chats(chat, plan_id=identifier(plan))
                    if result == "force_apply":
                        await self.transfer_controller.verify(self.today())
                    await self._refresh_controller_alerts()
                if action == "recalculate":
                    await self.refresh_dashboards(review_queue=True)
            case ["rr", revision]:
                await self.receipt_revisions.acknowledge(
                    chat, message_id, identifier(revision), source
                )
                await self._finish_other_chats(chat, revision_id=identifier(revision))
                result = "receipt_revision_acknowledged"
            case ["m", month, digest]:
                await self.months.confirm(chat, message_id, month, digest, source, self.today())
                await self._finish_other_chats(chat, month=month)
                result = "month_close"
            case ["ai", "retry", interaction]:
                context = source["raw_payload"]["context"]
                if self.assistant is None or context.get("flow") != "ai_error":
                    raise ValueError("Запрос для повтора недоступен")
                await self._answer_callback(event.id, "Повторяю запрос…")

                async def retry():
                    async with self._typing(chat):
                        answer = await self.assistant.retry_answer(
                            identifier(interaction),
                            session_id=self.session(chat),
                            chat=chat,
                            today=self.today(),
                        )
                    async with self.serial if self.background_answers else nullcontext():
                        await self._show_assistant_answer(
                            chat,
                            answer,
                            raw_tx_id=source["related_raw_tx_id"],
                            original=context.get("original"),
                            require_pending=context.get("require_pending", True),
                            replace_message=message_id,
                        )

                await self._run_or_queue_answer(chat, retry)
                return "ai_retry", ""
            case ["a", interaction, index]:
                if self.assistant is None or not re.fullmatch(r"[0-9]{1,3}", index):
                    raise ValueError("Предложение недоступно")
                context = source["raw_payload"]["context"]
                drafts = context.get("drafts", [])
                selected = next((draft for draft in drafts if draft["callback"] == data), None)
                if selected is None:
                    raise ValueError("Предложение недоступно")
                raw_id = source["related_raw_tx_id"]
                classification = selected["kind"] == "classification"
                before = (
                    await self.reviews.reimbursement_effect(raw_id)
                    if classification and raw_id
                    else 0
                )
                interaction_id = identifier(interaction)
                await self.assistant.confirm_draft(
                    interaction_id,
                    int(index),
                    session_id=self.session(chat),
                    require_pending=selected["kind"] == "classification"
                    and context.get("require_pending", True),
                    today=self.today(),
                    **actor,
                )
                original = context.get("original")
                goal = selected["kind"] == "goal"
                scheduled_expense = selected["kind"] == "scheduled_expense"
                remaining = [draft for draft in drafts if draft["callback"] != data]
                if classification and raw_id:
                    if self.reviews.cleanup:
                        request = None
                        if remaining:
                            async with self.db.transaction() as repo:
                                request = await repo.session.scalar(
                                    select(ai_interactions.c.telegram_message_id).where(
                                        ai_interactions.c.id == interaction_id
                                    )
                                )
                        await self._finish_other_chats(
                            chat, raw_id=raw_id, keep=message_id, keep_request=request
                        )
                    elif original:
                        original_context = await self.audit.context(chat, original)
                        parent = (
                            original_context["raw_payload"].get("context", {}).get("original")
                            if original_context
                            else None
                        )
                        await self.reviews.finish_review(chat, original, raw_id, original=parent)
                if self.cleanup and not remaining and not (classification and raw_id):
                    await self._remove_assistant_request(chat, interaction_id)
                buttons = tuple(
                    tuple(Button(**item) for item in row if item["callback"] != data)
                    for row in keyboard
                )
                reply_context = {
                    "kind": "ai_reply",
                    "raw_tx_id": raw_id,
                    "context": {
                        **context,
                        "drafts": remaining,
                        "flow": "ai_answer" if remaining else "ai_done",
                    },
                }
                if classification and raw_id and self.cleanup and not remaining:
                    await self.reviews.hide_card(chat, message_id, raw_id)
                elif (goal or scheduled_expense) and not remaining:
                    await self.client.finish(
                        chat,
                        message_id,
                        "✓ Цель создана" if goal else "✓ Добавлено в календарь",
                        cleanup=self.cleanup,
                        **reply_context,
                    )
                else:
                    await self.client.edit(
                        chat,
                        message_id,
                        source["text_content"] if remaining else "✓ Подтверждено",
                        tuple(row for row in buttons if row),
                        **reply_context,
                    )
                if goal:
                    result = "ai_goal_created"
                elif scheduled_expense:
                    result = "ai_expense_added"
                else:
                    result = "ai_confirm"
                if classification and raw_id:
                    await self._verify_after_review()
                    toast = await self.reviews.reimbursement_confirmation(
                        raw_id, before, "Записано"
                    )
                    await self._notify_fund_deficits(chat, raw_id)
            case _:
                raise ValueError("Кнопка устарела")
        if result in _REVIEW_COMPLETIONS or result in (
            "apply",
            "reconcile",
            "force_apply",
            "receipt_revision_acknowledged",
            "ai_confirm",
            "ai_goal_created",
            "month_close",
            "fund_cover",
        ):
            await self.refresh_dashboards(review_queue=True)
        return result, toast

    async def _answer_callback(self, event_id: str, answer: str) -> None:
        try:
            await self.client.transport.answer(event_id, self.audit.redact(answer))
        except TelegramAPIError as error:
            log.warning("telegram_callback_ack_failed", error_type=type(error).__name__)

    async def callback(self, event: CallbackQuery, audited: AuditedUpdate) -> str:
        if event.message is None or not (event.data or "").startswith("ai:retry:"):
            return await self._handle_callback(event)
        key = (event.message.chat.id, event.message.message_id, event.data)
        if key in self._ai_retries:
            await self._answer_callback(event.id, "Повторяю запрос…")
            return "ai_retry_in_progress"
        self._ai_retries.add(key)
        try:
            return await self._handle_callback(event)
        finally:
            self._ai_retries.remove(key)

    async def _handle_callback(self, event: CallbackQuery) -> str:
        async with self.serial:
            try:
                result, toast = await self._callback(event)
                answer = {
                    "defer": "Отложено",
                    "auto": "Автоподтверждение включено",
                    "apply": "✓ План применён",
                    "reconcile": "✓ План применён",
                    "force_apply": "✓ План применён",
                    "receipt_revision_acknowledged": "✓ Просмотрено",
                    "month_close": "✓ Месяц закрыт",
                    "ai_goal_created": "✓ Цель создана",
                    "ai_expense_added": "✓ Добавлено в календарь",
                }.get(result, toast)
                if result in ("income", "income_as", "income_other"):
                    seconds = self.plans.group_delay // timedelta(seconds=1)
                    if seconds:
                        delay = f"{seconds // 60} мин" if seconds % 60 == 0 else f"{seconds} сек"
                        answer = f"Доход учтён · план Водопада через {delay}"
                    else:
                        answer = "Доход учтён · считаю план"
            except (MessageUnchanged, MessageGone):
                result, answer = "stale", "Откройте актуальную карточку"
            except AlreadyClassifiedError as error:
                result, answer = "already_classified", str(error)
                await self.refresh_dashboards(review_queue=True)
            except ValueError as error:
                result, answer = "invalid", _safe_error(error)
            except SQLAlchemyError:
                raise
            except Exception as error:  # noqa: BLE001
                log.warning("telegram_callback_failed", error_type=type(error).__name__)
                result, answer = "temporary_error", "Действие временно недоступно"
            if result != "ai_retry" and (
                result != "controller_sync" or answer != "✓ Сверка обновлена"
            ):
                await self._answer_callback(event.id, answer)
            return result


def _event_arguments(text: str, today: date) -> tuple[str, date, int]:
    arguments = text.split(maxsplit=2)
    if len(arguments) != 3:
        raise ValueError(_EVENT_USAGE)
    day, amount, name = arguments
    date_match = re.fullmatch(r"([0-9]{1,2})\.([0-9]{1,2})", day)
    amount_match = re.fullmatch(r"([0-9]{1,13})(?:[,.]([0-9]{1,2}))?", amount)
    if date_match is None or amount_match is None:
        raise ValueError(_EVENT_USAGE)
    day_of_month, month = map(int, date_match.groups())
    year = today.year + ((month, day_of_month) < (today.month, today.day))
    try:
        when = date(year, month, day_of_month)
    except ValueError as error:
        raise ValueError("Укажите существующую дату") from error
    pennies = (amount_match[2] or "").ljust(2, "0")
    amount_minor = int(amount_match[1]) * 100 + int(pennies)
    if not 0 < amount_minor <= MAX_MINOR:
        raise ValueError("Укажите положительную сумму в рублях")
    return name, when, amount_minor


def _safe_error(error: ValueError) -> str:
    known = {
        "Parts must sum exactly to the transaction amount": "Суммы должны совпадать с чеком",
        "Every part must be positive whole minor units": "Суммы должны быть положительными",
        "Plan is stale; calculate a new proposal": "Бюджет изменился. Обновите план",
        "Not all planned transfers are present": "Дождитесь переводов и обновите сверку",
        "Several transactions match a planned transfer": "Найдено несколько похожих переводов",
        "Plan receipts changed after the transfers": "Сумма дохода изменилась, нужна сверка",
        "Operation changed during review": "Операция обновилась. Откройте её",
        "A modified plan must conserve income": "Общая сумма плана должна сохраниться",
        "Mandatory reserves are fixed": "Обязательные суммы фиксированы",
        "Cannot apply a plan to a closed period": "Период уже закрыт",
        "The month has not reached its last accounting day": "Месяц ещё не завершён",
        "The closing and receiving periods must be open": "Период уже закрыт",
        "Closing savings needs active primary source and destination": "Проверьте роли счетов",
        "Month close preview is stale": "План изменился. Повторите /close_month",
    }
    message = str(error)
    if message in known:
        return known[message]
    return formatted_text(message) if re.search("[А-Яа-яЁё]", message) else "Действие недоступно"
