from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import Text, cast, or_, select

from app.application.ledger_store import account_roles
from app.application.llm_ports import ToolCall
from app.application.timezone import configured_timezone
from app.infrastructure.db.models import (
    audit_log,
    envelopes,
    ledger_entries,
    one_off_goals,
    raw_transaction_revisions,
    raw_transactions,
    telegram_messages,
)

MAX_MINOR = 100_000_000_000_000
MAX_ID = 2**63 - 1
Month = Annotated[str, Field(pattern=r"^[1-9][0-9]{3}-(0[1-9]|1[0-2])$")]
Slug = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,99}$")]
PositiveMinor = Annotated[int, Field(ge=1, le=MAX_MINOR)]
TransactionId = Annotated[int, Field(ge=1, le=MAX_ID)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class SnapshotInput(_Input):
    year_month: Month


class TimelineInput(_Input):
    days: Annotated[int, Field(ge=1, le=45)] = 45


class SearchInput(_Input):
    query: Annotated[str, Field(max_length=200)] | None = None
    date_from: date | None = None
    date_to: date | None = None
    envelope_slug: Slug | None = None

    @model_validator(mode="after")
    def valid_range(self):
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("Invalid date range")
        return self


class SimulateExpenseInput(_Input):
    amount_minor: PositiveMinor
    date: date
    target_envelope_slug: Slug


class SimulateIncomeInput(_Input):
    income_slug: Slug
    new_amount_minor: Annotated[int, Field(ge=0, le=MAX_MINOR)]
    delay_days: Annotated[int, Field(ge=0, le=45)]


class GoalInput(_Input):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    amount_minor: PositiveMinor
    target_month: Month


class ScheduledExpenseInput(_Input):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    amount_minor: PositiveMinor
    date: date


class SplitItem(_Input):
    envelope_slug: Slug
    amount_minor: PositiveMinor


class ClassifyInput(_Input):
    raw_tx_id: TransactionId
    envelope_slug: Slug | None = None
    split_items: Annotated[list[SplitItem], Field(min_length=2, max_length=20)] | None = None
    one_off_goal_slug: Slug | None = None

    @model_validator(mode="after")
    def one_classification(self):
        if (
            sum(
                item is not None
                for item in (self.envelope_slug, self.split_items, self.one_off_goal_slug)
            )
            != 1
        ):
            raise ValueError("Choose one envelope, one goal, or a split")
        if self.split_items and len({item.envelope_slug for item in self.split_items}) != len(
            self.split_items
        ):
            raise ValueError("Duplicate envelope in split")
        return self


def closed_schema(model: type[BaseModel]) -> dict[str, Any]:
    def normalize(value: Any) -> Any:
        if isinstance(value, dict):
            result = {
                key: normalize(item)
                for key, item in value.items()
                if key not in {"default", "title"}
            }
            if result.get("type") == "object":
                result["required"] = list(result["properties"])
                result["additionalProperties"] = False
            return result
        if isinstance(value, list):
            return [normalize(item) for item in value]
        return value

    return normalize(model.model_json_schema())


@dataclass(frozen=True, slots=True)
class ToolContext:
    chat_id: int | None
    reply_raw_tx_id: int | None
    require_split: bool = False
    today: date | None = None


@dataclass(frozen=True, slots=True)
class ToolResult:
    data: dict[str, Any]
    draft_kind: str | None = None


@dataclass(frozen=True, slots=True)
class ToolSpec:
    description: str
    schema: type[BaseModel]
    run: Callable[..., Awaitable[ToolResult]]


async def classification_side(repo, row) -> tuple[str, int]:
    if row["tx_type"] == "income" or (
        row["tx_type"] == "transfer"
        and row["income_minor"] > 0
        and not (await account_roles(repo, row["account_from_id"]) - {"ignored"})
        and (await account_roles(repo, row["account_to_id"]) - {"ignored"})
    ):
        return "refund", row["income_minor"]
    return "expense", row["outcome_minor"]


class AiToolRegistry:
    def __init__(self, db, budget) -> None:
        self.db = db
        self.budget = budget
        self.tools = {
            "get_budget_snapshot": ToolSpec(
                "Остатки конвертов, недельный темп, фонды, возмещения и накопления.",
                SnapshotInput,
                self._snapshot,
            ),
            "get_cashflow_timeline": ToolSpec(
                "Прогноз остатка Шлюза, доходы, счета и дефициты на период до 45 дней.",
                TimelineInput,
                self._timeline,
            ),
            "search_transactions": ToolSpec(
                "Поиск операций, в том числе по названию или slug разовой цели, "
                "и истории сообщений и правок. Неизвестный фильтр передай null.",
                SearchInput,
                self._search,
            ),
            "simulate_expense": ToolSpec(
                "Оцени последствия покупки из выбранного конверта. Деньги в копейках.",
                SimulateExpenseInput,
                self._simulate_expense,
            ),
            "simulate_income_change": ToolSpec(
                "Оцени смену размера ближайшего дохода или его задержку. Ноль означает отмену.",
                SimulateIncomeInput,
                self._simulate_income,
            ),
            "propose_one_off_goal": ToolSpec(
                "Предложи черновик разовой цели. Пользователь подтверждает её кнопкой.",
                GoalInput,
                self._propose_goal,
            ),
            "propose_scheduled_expense": ToolSpec(
                "Предложи запланированный разовый расход на конкретную дату в ближайшие "
                "45 дней. Сумма в копейках, дата в формате ГГГГ-ММ-ДД. "
                "Расход появится в календаре после подтверждения пользователем.",
                ScheduledExpenseInput,
                self._propose_scheduled_expense,
            ),
            "propose_tx_classification": ToolSpec(
                "Предложи классификацию операции из текущего ответа на карточку. Передай "
                "ровно одно из envelope_slug, one_off_goal_slug или split_items (копейки). "
                "Остальные поля оставь null.",
                ClassifyInput,
                self._propose_classification,
            ),
        }

    def tool_definitions(self) -> tuple[dict[str, Any], ...]:
        return tuple(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": spec.description,
                    "strict": True,
                    "parameters": closed_schema(spec.schema),
                },
            }
            for name, spec in self.tools.items()
        )

    async def invoke(self, call: ToolCall, ctx: ToolContext) -> ToolResult:
        spec = self.tools.get(call.name)
        if spec is None:
            return ToolResult({"error": "Неизвестный инструмент"})
        if len(call.arguments) > 24_000:
            return ToolResult({"error": "Слишком большой запрос к инструменту"})
        try:
            options = spec.schema.model_validate_json(call.arguments)
        except ValidationError:
            return ToolResult({"error": "Недопустимые параметры инструмента"})
        try:
            return await spec.run(options, ctx)
        except ValueError:
            return ToolResult({"error": "Проверьте даты, сумму или выбранную категорию"})

    async def _snapshot(self, options: SnapshotInput, _ctx: ToolContext) -> ToolResult:
        return ToolResult(await self.budget.snapshot(options.year_month))

    async def _timeline(self, options: TimelineInput, _ctx: ToolContext) -> ToolResult:
        return ToolResult(await self.budget.timeline(options.days))

    async def _simulate_expense(
        self, options: SimulateExpenseInput, _ctx: ToolContext
    ) -> ToolResult:
        return ToolResult(
            await self.budget.simulate_expense(
                options.amount_minor, options.date, options.target_envelope_slug
            )
        )

    async def _simulate_income(self, options: SimulateIncomeInput, _ctx: ToolContext) -> ToolResult:
        return ToolResult(
            await self.budget.simulate_income_change(
                options.income_slug, options.new_amount_minor, options.delay_days
            )
        )

    async def _search(self, options: SearchInput, ctx: ToolContext) -> ToolResult:
        async with self.db.transaction() as repo:
            return ToolResult(await _search_transactions(repo, options, ctx.chat_id))

    async def _propose_goal(self, options: GoalInput, _ctx: ToolContext) -> ToolResult:
        return ToolResult(options.model_dump(), "goal")

    async def _propose_scheduled_expense(
        self, options: ScheduledExpenseInput, ctx: ToolContext
    ) -> ToolResult:
        today = ctx.today or datetime.now(ZoneInfo(configured_timezone())).date()
        if not today <= options.date <= today + timedelta(days=45):
            return ToolResult({"error": "Выберите дату в ближайшие 45 дней"})
        return ToolResult(options.model_dump(mode="json"), "scheduled_expense")

    async def _propose_classification(self, options: ClassifyInput, ctx: ToolContext) -> ToolResult:
        if options.raw_tx_id != ctx.reply_raw_tx_id:
            return ToolResult({"error": "Ответьте на карточку нужной операции"})
        async with self.db.transaction() as repo:
            row = await repo.get(raw_transactions, id=options.raw_tx_id, is_deleted=False)
            if not row:
                return ToolResult({"error": "Операция недоступна"})
            action, amount = await classification_side(repo, row)
            if not 0 < amount <= MAX_MINOR:
                return ToolResult({"error": "Сумма операции вне допустимого диапазона"})
            if options.one_off_goal_slug:
                if ctx.require_split:
                    return ToolResult({"error": "Для разбиения укажите минимум две категории"})
                goal = await repo.rows(
                    one_off_goals,
                    one_off_goals.c.slug == options.one_off_goal_slug,
                    one_off_goals.c.status.in_(("active", "funded")),
                )
                if not goal:
                    return ToolResult({"error": "Активная разовая цель не найдена"})
                goal = goal[0]
                return ToolResult(
                    {
                        "raw_tx_id": row["id"],
                        "action": action,
                        "parts": [
                            {
                                "one_off_goal_id": goal["id"],
                                "name": f"Цель: {goal['name']}",
                                "amount_minor": amount,
                            }
                        ],
                        "revision": row["updated_at"].isoformat(),
                    },
                    "classification",
                )
            items = options.split_items or [
                SplitItem(envelope_slug=options.envelope_slug, amount_minor=amount)
            ]
            if ctx.require_split and len(items) < 2:
                return ToolResult({"error": "Для разбиения укажите минимум две категории"})
            if sum(item.amount_minor for item in items) != amount:
                return ToolResult({"error": "Сумма частей не равна сумме операции"})
            categories = {
                item["slug"]: item
                for item in await repo.rows(
                    envelopes,
                    envelopes.c.is_active.is_(True),
                    envelopes.c.slug.in_([item.envelope_slug for item in items]),
                )
            }
            if len(categories) != len(items):
                return ToolResult({"error": "Категория отсутствует или выключена"})
            parts = [
                {
                    "envelope_id": categories[item.envelope_slug]["id"],
                    "envelope_slug": item.envelope_slug,
                    "name": categories[item.envelope_slug]["name"],
                    "amount_minor": item.amount_minor,
                }
                for item in items
            ]
            return ToolResult(
                {
                    "raw_tx_id": row["id"],
                    "action": action,
                    "parts": parts,
                    "revision": row["updated_at"].isoformat(),
                },
                "classification",
            )


def _category_postings(target, target_id):
    reversal = ledger_entries.alias("posting_reversal")
    effect = ledger_entries.c.entry_type
    adjusted = ledger_entries.c.projection_entry_type
    return (
        select(
            ledger_entries.c.raw_tx_id, target.c.slug, target.c.name, ledger_entries.c.amount_minor
        )
        .join(target, target_id == target.c.id)
        .where(
            or_(
                effect.in_(("expense", "refund")),
                (effect == "adjustment") & adjusted.in_(("expense", "refund")),
            ),
            ~select(reversal.c.id)
            .where(reversal.c.reverses_entry_id == ledger_entries.c.id)
            .exists(),
        )
        .subquery()
    )


async def _search_transactions(repo, options: SearchInput, chat_id: int | None) -> dict:
    tx = raw_transactions.c
    msg = telegram_messages.c
    rev = raw_transaction_revisions.c
    audit = audit_log.c
    envelope_amounts = _category_postings(envelopes, ledger_entries.c.envelope_id)
    goal_amounts = _category_postings(one_off_goals, ledger_entries.c.one_off_goal_id)
    conditions = []
    if options.date_from:
        conditions.append(tx.tx_date >= options.date_from)
    if options.date_to:
        conditions.append(tx.tx_date <= options.date_to)
    if options.envelope_slug:
        conditions.append(
            select(envelope_amounts.c.raw_tx_id)
            .where(
                envelope_amounts.c.raw_tx_id == tx.id,
                envelope_amounts.c.slug == options.envelope_slug,
            )
            .exists()
        )
    if options.query:
        q = options.query
        matches = [
            column.icontains(q, autoescape=True)
            for column in (tx.payee, tx.comment, tx.zenmoney_category, tx.zenmoney_tx_id)
        ]
        matches.append(
            select(goal_amounts.c.raw_tx_id)
            .where(
                goal_amounts.c.raw_tx_id == tx.id,
                or_(
                    goal_amounts.c.name.icontains(q, autoescape=True),
                    goal_amounts.c.slug.icontains(q, autoescape=True),
                ),
            )
            .exists()
        )
        if chat_id is not None:
            matches.append(
                select(msg.id)
                .where(
                    msg.chat_id == chat_id,
                    msg.related_raw_tx_id == tx.id,
                    or_(
                        msg.text_content.icontains(q, autoescape=True),
                        msg.voice_transcript.icontains(q, autoescape=True),
                    ),
                )
                .exists()
            )
        matches.append(
            select(rev.id)
            .where(
                rev.raw_tx_id == tx.id, cast(rev.changed_fields, Text).icontains(q, autoescape=True)
            )
            .exists()
        )
        matches.append(
            select(audit.id)
            .where(
                audit.entity_type == "raw_transaction",
                audit.entity_id == cast(tx.id, Text),
                or_(
                    audit.reason.icontains(q, autoescape=True),
                    cast(audit.before_state, Text).icontains(q, autoescape=True),
                    cast(audit.after_state, Text).icontains(q, autoescape=True),
                ),
            )
            .exists()
        )
        if q.isascii() and q.isdecimal() and int(q) <= MAX_ID:
            matches.append(tx.id == int(q))
        conditions.append(or_(*matches))
    rows = (
        await repo.session.execute(
            select(
                tx.id,
                tx.tx_date,
                tx.tx_timestamp,
                tx.tx_type,
                tx.payee,
                tx.comment,
                tx.outcome_minor,
                tx.income_minor,
                tx.review_status,
                tx.is_hold,
                tx.is_deleted,
                tx.missing_in_latest_sync,
            )
            .where(*conditions)
            .order_by(tx.tx_date.desc(), tx.created_at.desc(), tx.zenmoney_tx_id.desc())
            .limit(25)
        )
    ).mappings()
    operations = [_json_row(row) for row in rows]
    ids = [row["id"] for row in operations]
    by_id = {row["id"]: row for row in operations}
    for field, amounts in (
        ("envelope_amounts_minor", envelope_amounts),
        ("goal_amounts_minor", goal_amounts),
    ):
        for operation in operations:
            operation[field] = {}
        if ids:
            for raw_id, slug, amount in await repo.session.execute(
                select(amounts.c.raw_tx_id, amounts.c.slug, amounts.c.amount_minor).where(
                    amounts.c.raw_tx_id.in_(ids)
                )
            ):
                by_slug = by_id[raw_id][field]
                by_slug[slug] = by_slug.get(slug, 0) + amount

    async def history(columns, *filters, order):
        rows = (
            await repo.session.execute(
                select(*columns).where(*filters).order_by(order.desc()).limit(25)
            )
        ).mappings()
        return [_json_row(row) for row in rows]

    revisions = await history(
        (rev.raw_tx_id, rev.revision_no, rev.changed_fields, rev.created_at),
        rev.raw_tx_id.in_(ids),
        order=rev.id,
    )
    edits = await history(
        (
            audit.entity_id,
            audit.action,
            audit.before_state,
            audit.after_state,
            audit.reason,
            audit.created_at,
        ),
        audit.entity_type == "raw_transaction",
        audit.entity_id.in_(list(map(str, ids))),
        order=audit.id,
    )
    messages = []
    if chat_id is not None:
        filters = [msg.chat_id == chat_id]
        linked = msg.related_raw_tx_id.in_(ids)
        if options.query and not options.envelope_slug:
            timezone = ZoneInfo(configured_timezone())
            match = or_(
                msg.text_content.icontains(options.query, autoescape=True),
                msg.voice_transcript.icontains(options.query, autoescape=True),
            )
            if options.date_from:
                match &= msg.created_at >= datetime.combine(options.date_from, time.min, timezone)
            if options.date_to and options.date_to != date.max:
                match &= msg.created_at < datetime.combine(
                    options.date_to + timedelta(days=1), time.min, timezone
                )
            linked = or_(linked, match)
        messages = await history(
            (
                msg.direction,
                msg.message_type,
                msg.text_content,
                msg.voice_transcript,
                msg.related_raw_tx_id,
                msg.created_at,
            ),
            *filters,
            linked,
            order=msg.id,
        )
    return {
        "transactions": operations,
        "revisions": revisions,
        "edits": edits,
        "messages": messages,
    }


def _json_row(row):
    return {
        key: value.isoformat() if isinstance(value, date) else value for key, value in row.items()
    }
