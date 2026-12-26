from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from itertools import pairwise
from typing import Literal

from sqlalchemy import BigInteger, and_, case, func, or_, select, text

from app.application.baseline_service import baseline_boundary, pre_baseline_decision, read_baseline
from app.application.ledger_store import (
    GoalPostingTotals,
    goal_posting_breakdown,
    net_reimbursement,
    read_envelopes,
    read_prior_rollover_balances,
    read_states,
)
from app.application.reimbursement_matches import MATCH_WINDOW, observed_transfer_ids
from app.application.review_queries import pending_review_operation
from app.application.review_service import eligible_purchases
from app.application.scheduled_expenses import RESERVE_NOTE, read_gap_reserve
from app.application.timezone import configured_timezone
from app.application.transfer_controller import (
    VERIFICATION_DAYS,
    read_account_adjustments,
    read_manual_account_buffer,
)
from app.application.waterfall_service import passive_balances, read_cashflow_snapshot
from app.budget_config import savings_target_minor, subscriptions
from app.domain.cashflow import DailyPurchase, bill_occurrences, projected_cashflow, state_for
from app.domain.models import (
    BudgetSnapshot,
    Envelope,
    EnvelopeState,
    ForecastExpense,
    daily_balance,
)
from app.domain.weekly import (
    DAY,
    PRORATED_WEEKLY,
    accounting_date,
    budget_week_end,
    month_end,
    month_key,
    week_start,
    weekly_status,
)
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    allocation_plans,
    audit_log,
    budget_periods,
    envelopes,
    income_sources,
    ledger_entries,
    merchant_rules,
    one_off_goals,
    raw_transactions,
    sync_state,
)

EFFECT = func.coalesce(ledger_entries.c.projection_entry_type, ledger_entries.c.entry_type)
EFFECTIVE_DATE = func.coalesce(ledger_entries.c.effective_date, raw_transactions.c.tx_date)
READ_ONLY = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
_ENVELOPE_DISPLAY_NAMES = {
    "subscriptions": "Подписки",
    "health_fixed": "Здоровье",
    "pass_1": "Проездной",
    "mobile_1": "Связь",
}
ENVELOPE_DESCRIPTIONS = {
    "subscriptions": "Ежемесячные подписки и резерв на годовые сервисы",
    "health_fixed": "Два регулярных платежа в месяц. Неиспользованный остаток уходит в Накопления.",
    "pass_1": "Общественный транспорт",
    "gym_1": "Абонемент в спортзал",
    "mobile_1": "Мобильная связь",
    "jkh": "Коммунальные платежи. Остаток переносится на следующий месяц.",
    "loans": "Плановые платежи по кредитам",
    "groceries": "Супермаркеты и доставка продуктов",
    "cafes": "Кафе, рестораны, доставка еды и булочные",
    "lunch": "Питание вне дома в рабочие дни",
    "household": "Бытовая химия и мелочи для дома",
    "leisure": "Кино, игры, выставки и выходные",
    "barbershop": "Уход и стрижки",
    "taxi_carshare": "Такси, каршеринг и разовые поездки",
    "pharmacy": "Лекарства, анализы и врачи",
    "clothes_care": "Одежда, обувь и базовый уход",
    "gifts_flowers": "Подарки на праздники и цветы",
    "tech_big": "Техника и крупные покупки в дом",
    "travel": "Авиабилеты, поезда, отели и отпуск",
}
INCOME_DESCRIPTIONS = {
    "salary": "Основной доход",
    "bonus": "Дополнительный доход вне основного прогноза",
}
ENVELOPE_DESCRIPTION_ITEMS = {
    "subscriptions": (
        *(f"{name} · {rub} ₽/мес" for name, rub in subscriptions().items()),
        "Остаток переносится на годовые сервисы в этом же конверте",
    ),
}
RULE_FIELDS = (
    "id",
    "pattern",
    "match_type",
    "action",
    "target_envelope_id",
    "auto_approve",
    "never_auto_approve",
    "is_active",
    "confirmed_count",
    "override_count",
)
WEEKLY_MODES = PRORATED_WEEKLY | {"strict_weekly_fixed"}
_BREAKDOWN_LABELS = {
    "goals": "Разовые цели",
    "mandatory": "Обязательные счета",
    "mandatory_unreserved": "Оплачено без резерва",
    "funds": "Фонды редких трат",
    "gap_reserve": "Резерв под разовые расходы",
    "released_goal": "Остаток закрытых целей",
    "released_expense": "Освобождено из разовых расходов",
    "reimbursement": "К возврату на карту",
    "daily": "Повседневные конверты",
    "elsewhere": "На дополнительной карте",
    "daily_overspend": "Перерасход конвертов",
    "savings": "Накоплено по журналу",
    "credit_card": "Долг по кредитке",
    "adjustment": "Корректировки сверки",
    "passive_income": "Проценты и кэшбэк",
}


@dataclass(frozen=True, slots=True)
class AccountBalanceAudit:
    account_id: int
    title: str
    bank_minor: int
    budget_minor: int
    difference_minor: int
    status: Literal["balanced", "discrepancy", "pending_review", "reimbursement_pending"]
    components_minor: dict[str, int] = field(default_factory=dict)
    component_details: dict[str, str] = field(default_factory=dict)
    hint: str | None = None
    mirror_discrepancy: bool = False
    related_operations: tuple[str, ...] = ()

    def breakdown(self) -> list[dict[str, str | int]]:
        rows: list[dict[str, str | int]] = []
        has_amounts = any(self.components_minor.values())
        for key, label in _BREAKDOWN_LABELS.items():
            if key not in self.components_minor:
                continue
            amount = self.components_minor[key]
            if not amount and has_amounts:
                continue
            if key == "reimbursement" and "daily" in self.components_minor:
                label = "Оплачено за Шлюз/Фонды" if amount < 0 else "Вернуть на Шлюз"
            elif key == "reimbursement":
                label = "Временно на карте" if amount < 0 else "Вернуть на карту"
            elif key == "adjustment" and amount > 0 and "daily" in self.components_minor:
                label = "Буфер карты"
            rows.append(
                {
                    "label": label,
                    "amount_minor": amount,
                    "detail": self.component_details.get(key, ""),
                }
            )
        if (
            "daily" in self.components_minor
            and self.difference_minor > 100
            and not self.mirror_discrepancy
        ):
            rows.append(
                {
                    "label": "Нераспределённый остаток",
                    "amount_minor": self.difference_minor,
                    "detail": "Деньги на карте вне конвертов",
                }
            )
        return rows


@dataclass(frozen=True, slots=True)
class BalanceAudit:
    accounts: tuple[AccountBalanceAudit, ...]
    unverified_plan_count: int
    review_count: int


def _envelope_count(count: int) -> str:
    endings = {1: "конверт", 2: "конверта", 3: "конверта", 4: "конверта"}
    noun = "конвертов" if 11 <= count % 100 <= 14 else endings.get(count % 10, "конвертов")
    return f"{count} {noun}"


def envelope_display_name(slug: str, fallback: str) -> str:
    return _ENVELOPE_DISPLAY_NAMES.get(slug, fallback)


async def next_unconfirmed_income(repo, snapshot: BudgetSnapshot) -> tuple[date | None, str | None]:
    upcoming = [
        income
        for income in snapshot.expected_income
        if income.is_reliable and not income.is_confirmed and income.date >= snapshot.as_of
    ]
    day = min((income.date for income in upcoming), default=None)
    if day is None:
        return None, None
    sources = await repo.rows(
        income_sources,
        income_sources.c.id.in_({income.source_id for income in upcoming if income.date == day}),
        order_by=(income_sources.c.id,),
    )
    return day, " + ".join(source["name"] for source in sources) or None


async def _pending_review_count(repo) -> int:
    return await repo.session.scalar(
        select(func.count()).select_from(raw_transactions).where(pending_review_operation())
    )


async def auxiliary_refunds(repo, primary, today):
    binding = account_role_bindings.c
    extra = dict(
        (
            await repo.session.execute(
                select(accounts.c.id, accounts.c.title)
                .join(account_role_bindings)
                .where(
                    binding.role == "daily_card",
                    binding.account_id != primary,
                    accounts.c.is_active,
                    ~accounts.c.is_archived,
                    accounts.c.currency == "RUB",
                )
            )
        ).all()
    )
    if not extra:
        return {}
    raw = raw_transactions.c
    ledger = ledger_entries.c
    base = await read_baseline(repo)
    valid = [
        ~raw.is_deleted,
        ~raw.missing_in_latest_sync,
        raw.tx_date <= today,
        ~pre_baseline_decision(raw.id),
    ]
    if base:
        valid.append(~baseline_boundary(base).before(raw))
    statement = (
        select(
            raw.id,
            raw.tx_date,
            raw.account_to_id,
            raw.account_from_id,
            envelopes.c.name,
            EFFECT,
            func.sum(ledger.amount_minor),
        )
        .select_from(
            ledger_entries.join(raw_transactions, ledger.raw_tx_id == raw.id).join(
                envelopes, ledger.envelope_id == envelopes.c.id
            )
        )
        .where(
            *valid,
            envelopes.c.layer == "daily",
            EFFECT.in_(("refund", "expense")),
            or_(raw.account_to_id.in_(extra), raw.account_from_id.in_(extra)),
        )
        .group_by(raw.id, envelopes.c.name, EFFECT)
    )
    events = []
    for number, day, target, source, name, effect, amount in await repo.session.execute(statement):
        card = target if effect == "refund" else source
        if card in extra and amount:
            events.append((day, int(amount), card, number, name))
    transfers = select(raw.tx_date, raw.outcome_minor, raw.account_from_id, raw.id).where(
        *valid,
        raw.ingested_live,
        raw.tx_type == "transfer",
        ~raw.is_hold,
        raw.account_from_id.in_(extra),
        raw.account_to_id == primary,
        raw.outcome_minor == raw.income_minor,
        raw.outcome_minor > 0,
    )
    for day, amount, source, number in await repo.session.execute(transfers):
        events.append((day, amount, source, number, ""))
    lots = defaultdict(deque)
    for day, amount, card, number, name in sorted(events):
        if amount < 0:
            lots[card].append([number, name, -amount])
        while amount > 0 and lots[card]:
            lot = lots[card][0]
            spent = min(amount, lot[2])
            amount -= spent
            lot[2] -= spent
            if not lot[2]:
                lots[card].popleft()
    return {card: (extra[card], list(items)) for card, items in lots.items() if items}


async def audit_account_balances(
    repo,
    today: date,
    *,
    snapshot: BudgetSnapshot | None = None,
    prior: dict[int, int] | None = None,
    review_count: int | None = None,
    reimbursement: int | None = None,
) -> BalanceAudit:
    month = month_key(today)
    if snapshot is None:
        snapshot = await read_cashflow_snapshot(repo, today)
    if prior is None:
        prior = await read_prior_rollover_balances(repo, month)
    if review_count is None:
        review_count = await _pending_review_count(repo)
    roles = snapshot.role_accounts
    components: dict[int, dict[str, int]] = {}
    details: dict[int, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for role, component in (
        ("daily_card", "daily"),
        ("gateway", "mandatory"),
        ("sinking_funds", "funds"),
        ("sinking_funds", "goals"),
        ("savings", "savings"),
    ):
        if role in roles:
            components.setdefault(roles[role], {})[component] = 0
    states = {(state.envelope_id, state.year_month): state for state in snapshot.states}
    for envelope in snapshot.envelopes:
        account_id = roles.get(envelope.account_role)
        if account_id not in components:
            continue
        account_parts = components[account_id]
        state = state_for(states, envelope.id, month, envelope.monthly_plan_minor)
        name = envelope_display_name(envelope.slug, envelope.name)
        if envelope.layer == "daily":
            available = daily_balance(state.allocated_minor, state.spent_minor)
            component = "daily_overspend" if available < 0 else "daily"
            account_parts[component] = account_parts.get(component, 0) + available
            if available:
                details[account_id][component].append(name)
            for future in snapshot.states:
                if future.envelope_id == envelope.id and future.year_month > month:
                    reserved = daily_balance(future.allocated_minor, future.spent_minor)
                    if reserved > 0:
                        account_parts["daily"] += reserved
                        details[account_id]["daily"].append(f"{name} · {future.year_month}")
            continue
        balances = [
            (state, state.available_minor + prior.get(envelope.id, 0)),
            *(
                (item, item.available_minor)
                for item in snapshot.states
                if item.envelope_id == envelope.id and item.year_month > month
            ),
        ]
        if envelope.layer == "sinking_fund":
            amounts = {"funds": sum(balance for _, balance in balances)}
        else:
            amounts = {
                "mandatory": sum(max(0, balance) for _, balance in balances),
                "mandatory_unreserved": sum(
                    min(0, balance) for item, balance in balances if item.spent_minor > 0
                ),
            }
        for component, amount in amounts.items():
            if amount:
                account_parts[component] = account_parts.get(component, 0) + amount
                detail = f"{name} · с дохода" if component == "mandatory_unreserved" else name
                details[account_id][component].append(detail)
    if "sinking_funds" in roles:
        goal_account = roles["sinking_funds"]
        components[goal_account]["goals"] = sum(goal.available_minor for goal in snapshot.goals)
        reserved_goals = [goal.id for goal in snapshot.goals if goal.available_minor]
        if reserved_goals:
            details[goal_account]["goals"].extend(
                row["name"]
                for row in await repo.rows(
                    one_off_goals,
                    one_off_goals.c.id.in_(reserved_goals),
                    order_by=(one_off_goals.c.id,),
                )
            )
    primary = roles.get("daily_card")
    locations = await auxiliary_refunds(repo, primary, today) if primary else {}
    for card, (title, lots) in locations.items():
        amount = sum(lot[2] for lot in lots)
        balance = await repo.get(accounts, id=card)
        if balance["current_balance_minor"] < amount:
            continue
        parts = components[primary]
        parts["elsewhere"] = parts.get("elsewhere", 0) - amount
        for number, name, value in lots:
            details[primary]["elsewhere"].append(
                f"{title} · {name} · №{number} · {value // 100},{value % 100:02d} ₽"
            )
    if reimbursement is None:
        reimbursement = snapshot.net_reimbursement_minor
    if reimbursement:
        if "daily_card" in roles:
            components[roles["daily_card"]]["reimbursement"] = -reimbursement
        payer = (
            roles.get("gateway", roles.get("sinking_funds"))
            if reimbursement < 0
            else roles.get("sinking_funds", roles.get("gateway"))
        )
        if payer is not None:
            account_parts = components[payer]
            account_parts["reimbursement"] = account_parts.get("reimbursement", 0) + reimbursement
    if "gateway" in roles:
        gap = await read_gap_reserve(repo, month)
        if gap > 0:
            components[roles["gateway"]]["gap_reserve"] = int(gap)
            details[roles["gateway"]]["gap_reserve"].extend(
                expense.name
                for expense in snapshot.forecast_expenses
                if snapshot.scheduled_expense_reserves.get(expense.key)
            )
    if "savings" in roles:
        savings = await repo.session.scalar(
            select(func.coalesce(func.sum(ledger_entries.c.amount_minor), 0)).where(
                EFFECT == "savings_in"
            )
        )
        components[roles["savings"]]["savings"] = int(savings)

    recent_plans = await repo.rows(
        allocation_plans,
        allocation_plans.c.status.in_(("applied", "modified_and_applied")),
        allocation_plans.c.applied_at >= datetime.now(UTC) - VERIFICATION_DAYS,
    )
    credit = roles.get("credit_card_pool")
    if credit is not None and any(
        plan["basis"].get("credit_card_account_id") == credit
        and any(
            movement["account_to_id"] == credit
            for movement in plan["transfer_summary"].get("transfers", ())
        )
        for plan in recent_plans
    ):
        components.setdefault(credit, {})["credit_card"] = -snapshot.credit_card_outstanding_minor

    baseline = await read_baseline(repo)
    if "sinking_funds" in roles:
        unused = await repo.session.scalar(
            select(func.sum(audit_log.c.after_state["amount_minor"].astext.cast(BigInteger))).where(
                audit_log.c.action == "release_unused_goal",
                audit_log.c.id > (baseline["id"] if baseline else 0),
            )
        )
        if unused:
            components[roles["sinking_funds"]]["released_goal"] = int(unused)
    if "gateway" in roles:
        released = await repo.session.scalar(
            select(-func.sum(ledger_entries.c.amount_minor))
            .join(audit_log, audit_log.c.id == ledger_entries.c.audit_log_id)
            .where(
                ledger_entries.c.note == RESERVE_NOTE,
                EFFECT == "gap_reserve",
                audit_log.c.action.in_(("delete_expense", "update_expense")),
                audit_log.c.id > (baseline["id"] if baseline else 0),
            )
        )
        if released:
            components[roles["gateway"]]["released_expense"] = int(released)
    for account_id, value in (await passive_balances(repo)).items():
        if account_id in components and value:
            components[account_id]["passive_income"] = value
    adjustments = await read_account_adjustments(repo)
    result = []
    for row in await repo.rows(
        accounts,
        accounts.c.id.in_(components),
        accounts.c.is_active.is_(True),
        accounts.c.is_archived.is_(False),
        accounts.c.currency == "RUB",
        order_by=(accounts.c.id,),
    ):
        account_id = row["id"]
        account_parts = components[account_id]
        expected = sum(account_parts.values())
        adjustment = adjustments.get(account_id, 0)
        if account_id == credit:
            manual_buffer = await read_manual_account_buffer(repo, account_id)
            transfer_adjustment = adjustment - manual_buffer
            budget = (
                min(expected, transfer_adjustment) + max(0, transfer_adjustment) + manual_buffer
            )
        else:
            budget = expected + adjustment
        if budget != expected:
            account_parts["adjustment"] = budget - expected
        bank = row["current_balance_minor"]
        difference = bank - budget
        tolerance = 500
        if abs(difference) <= tolerance:
            status = "reimbursement_pending" if account_parts.get("reimbursement") else "balanced"
        elif review_count:
            status = "pending_review"
        else:
            status = "discrepancy"
        result.append(
            AccountBalanceAudit(
                account_id,
                row["title"],
                bank,
                budget,
                difference,
                status,
                account_parts,
                {
                    key: _envelope_count(len(names)) if key == "daily" else ", ".join(names)
                    for key, names in details[account_id].items()
                },
            )
        )
    by_id = {item.account_id: item for item in result}
    card = by_id.get(roles.get("daily_card"))
    gateway = by_id.get(roles.get("gateway", roles.get("sinking_funds")))
    if (
        card
        and gateway
        and abs(card.difference_minor) > 500
        and card.difference_minor * gateway.difference_minor < 0
        and abs(gateway.difference_minor) > 500
    ):
        result = [
            replace(item, mirror_discrepancy=True) if item in (card, gateway) else item
            for item in result
        ]
    raw = raw_transactions.c
    for index, item in enumerate(result):
        if item.status != "discrepancy":
            continue
        incoming = item.difference_minor > 0
        account = raw.account_to_id if incoming else raw.account_from_id
        amount = raw.income_minor if incoming else raw.outcome_minor
        matches = await repo.session.execute(
            select(raw.id, raw.tx_date)
            .where(
                account == item.account_id,
                amount == abs(item.difference_minor),
                raw.ingested_live,
                ~raw.is_deleted,
                ~raw.missing_in_latest_sync,
                ~pre_baseline_decision(raw.id),
                raw.tx_date.between(today - MATCH_WINDOW, today),
            )
            .order_by(raw.tx_date.desc(), raw.created_at.desc(), raw.zenmoney_tx_id)
            .limit(3)
        )
        result[index] = replace(
            item, related_operations=tuple(f"№{number} от {day:%d.%m}" for number, day in matches)
        )
    return BalanceAudit(
        tuple(replace(item, hint=_balance_hint(item, roles)) for item in result),
        sum(bool(plan["basis"].get("needs_transfer_verification")) for plan in recent_plans),
        review_count,
    )


def _reimbursement_amount(minor: int) -> str:
    rubles, cents = divmod(abs(minor), 100)
    whole = f"{rubles:,}".replace(",", " ")
    return f"{whole},{cents:02d} ₽" if cents else f"{whole} ₽"


def _balance_hint(item: AccountBalanceAudit, roles) -> str | None:
    if item.status == "pending_review":
        return "Разберите операции в Telegram. Сверка обновится сама."
    if item.status == "reimbursement_pending":
        on_card = item.account_id == roles.get("daily_card")
        reimbursement = item.components_minor["reimbursement"]
        amount = _reimbursement_amount(reimbursement)
        if on_card:
            if reimbursement > 0:
                return (
                    "Эти деньги относятся к Шлюзу или целям. Переведите на Шлюз, "
                    "оплатите ими покупку по цели с Карты или оставьте — "
                    "зачтутся при следующем пополнении."
                )
            return f"{amount} к возврату со Шлюза"
        if reimbursement < 0:
            return f"{amount} временно на карте"
        return "Переведите на карту или дождитесь ближайшего Водопада."
    if item.status == "balanced":
        return None
    difference = item.difference_minor
    if item.mirror_discrepancy:
        return "На Карте и Шлюзе разница в разные стороны. Сначала проверьте переводы между ними."
    if difference > 0 and item.account_id == roles.get("daily_card"):
        reimbursement = item.components_minor.get("reimbursement", 0)
        if reimbursement > 0:
            amount = _reimbursement_amount(reimbursement)
            return (
                f"Из них {amount} осталось на карте за покупку со Шлюза. "
                "Верните эту сумму или зачтите её при следующем возврате на карту."
            )
        return (
            "Это может быть остаток от неучтённых переводов, кэшбэк или стартовые копейки. "
            "Добавьте в конверт или оставьте буфером карты."
        )
    if difference > 0:
        return "Это может быть кэшбэк, проценты или неучтённый перевод."
    if item.account_id == roles.get("daily_card"):
        return (
            "В банке меньше, чем в конвертах — возможно, операция ещё не пришла из Zenmoney, "
            "отмечена «Не учитывать» или был перевод на игнорируемый счёт."
        )
    return "Проверьте оплаты без резерва и переводы между счетами."


def rollover_bill_reserved(
    envelope: Envelope, state: EnvelopeState, *, prior_minor: int = 0
) -> bool:
    return (
        envelope.layer == "mandatory"
        and envelope.rollover
        and state.plan_minor > 0
        and state.spent_minor == 0
        and state.available_minor + prior_minor >= state.plan_minor
    )


def today_in(timezone: str) -> date:
    return accounting_date(datetime.now(UTC), timezone)


async def weekly_activity(repo, start: date, end: date):
    result = await repo.session.execute(
        select(ledger_entries.c.envelope_id, EFFECTIVE_DATE, ledger_entries.c.amount_minor)
        .outerjoin(raw_transactions, ledger_entries.c.raw_tx_id == raw_transactions.c.id)
        .where(
            ledger_entries.c.envelope_id.is_not(None),
            EFFECT.in_(("expense", "refund")),
            EFFECTIVE_DATE.between(start, end),
        )
        .order_by(EFFECTIVE_DATE, ledger_entries.c.id)
    )
    mapped = defaultdict(list)
    for envelope_id, day, amount in result:
        mapped[envelope_id].append((day, amount))
    return mapped


def _eligible_transfers(from_ids: list[int], to_ids: list[int]):
    return (
        raw_transactions.c.tx_type == "transfer",
        raw_transactions.c.account_from_id.in_(from_ids),
        raw_transactions.c.account_to_id.in_(to_ids),
        raw_transactions.c.account_from_id != raw_transactions.c.account_to_id,
        raw_transactions.c.outcome_minor > 0,
        raw_transactions.c.income_minor > 0,
        raw_transactions.c.is_hold.is_(False),
        raw_transactions.c.is_deleted.is_(False),
        raw_transactions.c.missing_in_latest_sync.is_(False),
    )


async def reimbursement_transfers(
    repo, grouped: dict[str, list[int]], *, exact_only: bool, include_reverse: bool = False
):
    gateways = grouped.get("gateway", []) + grouped.get("sinking_funds", [])
    cards = grouped.get("daily_card", [])
    forward = and_(*_eligible_transfers(gateways, cards))
    directions = (
        or_(forward, and_(*_eligible_transfers(cards, gateways))) if include_reverse else forward
    )
    result = await repo.session.execute(
        select(raw_transactions)
        .where(directions, ~pre_baseline_decision(raw_transactions.c.id))
        .order_by(
            raw_transactions.c.tx_date.desc(),
            raw_transactions.c.created_at.desc(),
            raw_transactions.c.id.desc(),
        )
    )
    blocked = await observed_transfer_ids(repo)
    used = defaultdict(int)
    base = await read_baseline(repo)
    boundary = baseline_boundary(base) if base else None
    for event in await repo.rows(
        audit_log,
        audit_log.c.entity_type == "raw_transaction",
        audit_log.c.action.in_(
            ("confirm_reimbursement", "record_cross_account_advance", "dismiss_unexpected_transfer")
        ),
    ):
        number = int(event["entity_id"])
        state = event["after_state"] or {}
        if state.get("partial"):
            used[number] += state["settled_minor"]
        else:
            blocked.add(number)
    transfers = []
    for row in result.mappings():
        number = row["id"]
        if number in blocked or (boundary and boundary.excludes(row)):
            continue
        amount = min(row["income_minor"], row["outcome_minor"]) - used[number]
        if amount <= 0:
            continue
        reverse = row["account_from_id"] in cards
        purchases = [] if reverse or used[number] else await eligible_purchases(repo, row)
        if not reverse and exact_only and not purchases:
            continue
        transfers.append(
            {
                "raw_tx_id": number,
                "direction": "card_to_gateway" if reverse else "gateway_to_card",
                "date": row["tx_date"].isoformat(),
                "amount_minor": amount,
                **({"previous_minor": used[number]} if used[number] else {}),
                **(
                    {
                        "purchases": [
                            {
                                "id": item["id"],
                                "date": item["tx_date"].isoformat(),
                                "name": item["payee"] or item["comment"] or "Покупка",
                            }
                            for item in purchases
                        ]
                    }
                    if purchases
                    else {}
                ),
            }
        )
    return transfers


async def _savings_curve(repo, account_id, balance, start, through):
    if account_id is None or balance is None or start > through:
        return []
    tx = raw_transactions.c
    delta = case((tx.account_to_id == account_id, tx.income_minor), else_=0) - case(
        (tx.account_from_id == account_id, tx.outcome_minor), else_=0
    )
    rows = await repo.session.execute(
        select(tx.tx_date, func.sum(delta))
        .where(
            tx.tx_date.between(start, through),
            ~tx.is_deleted,
            ~tx.missing_in_latest_sync,
            ~tx.is_hold,
            or_(tx.account_from_id == account_id, tx.account_to_id == account_id),
        )
        .group_by(tx.tx_date)
    )
    changes = dict(rows.all())
    points = []
    day = through
    while day >= start:
        points.append(balance)
        balance -= int(changes.get(day, 0))
        day -= DAY
    return [balance, *reversed(points)]


async def _store_report(repo, month, at):
    lines = ledger_entries.c
    tx = raw_transactions.c
    baseline = await read_baseline(repo)
    since = date.fromisoformat(baseline["after_state"]["as_of"]) if baseline else date.min
    previous_end = at.replace(day=1) - DAY
    previous = month_key(previous_end)
    shop = func.coalesce(
        func.nullif(func.trim(tx.payee_normalized), ""),
        func.nullif(func.lower(func.trim(tx.payee)), ""),
        "Без названия",
    )
    amounts = (
        select(
            lines.envelope_id.label("eid"),
            shop.label("shop"),
            lines.raw_tx_id,
            lines.year_month.label("period"),
            func.max(EFFECTIVE_DATE).label("day"),
            func.sum(lines.amount_minor).label("amount"),
        )
        .outerjoin(raw_transactions, tx.id == lines.raw_tx_id)
        .where(
            lines.year_month.in_([month, previous]),
            lines.envelope_id.is_not(None),
            EFFECT.in_(("expense", "refund")),
            lines.audit_log_id > (baseline["id"] if baseline else 0),
        )
        .group_by(lines.envelope_id, shop, lines.raw_tx_id, lines.year_month)
    )
    shops = []
    visits = defaultdict(set)
    bills = defaultdict(int)
    totals = defaultdict(int)
    cutoff = min(previous_end.day, at.day)
    comparable = since <= previous_end.replace(day=1)
    by_store = {}
    for eid, name, raw_id, period, day, amount in await repo.session.execute(amounts):
        if not amount:
            continue
        value = int(amount)
        if not day or month_key(day) != period:
            comparable = False
        elif day.day <= cutoff:
            totals[eid] += value if period == month else -value
        if period != month:
            continue
        row = by_store.setdefault((eid, name), dict.fromkeys(["net", "count", "gross"], 0))
        row["net"] += value
        if raw_id and value > 0:
            row["count"] += 1
            row["gross"] += value
            if name != "Без названия":
                visits[name].add(raw_id)
        if raw_id:
            bills[(raw_id, name)] += value
    merchants = defaultdict(lambda: dict.fromkeys(["net", "count", "gross"], 0))
    for (_, name), value in bills.items():
        if value > 0:
            merchants[name]["count"] += 1
            merchants[name]["gross"] += value
    for (eid, name), row in sorted(by_store.items()):
        merchants[name]["net"] += row["net"]
        shops.append({"id": eid, "name": name, **row})
    largest = max(bills.items(), key=lambda x: x[1], default=None)
    frequent = max(visits, key=lambda name: (len(visits[name]), name), default=None)
    return {
        "shops": shops,
        "merchants": [{"name": name, **row} for name, row in sorted(merchants.items())],
        "store_stats": {
            "day": cutoff if comparable else None,
            "changes": dict(totals) if comparable else {},
            "largest": {"name": largest[0][1], "amount": largest[1]}
            if largest and largest[1] > 0
            else None,
            "frequent": {"name": frequent, "count": len(visits[frequent])} if frequent else None,
        },
    }


async def _month_result(repo, month, as_of, savings_id):
    baseline = await read_baseline(repo)
    start = date.fromisoformat(f"{month}-01")
    if baseline:
        start = max(start, date.fromisoformat(baseline["after_state"]["as_of"]))
    plan = allocation_plans.c
    first = date.fromisoformat(f"{month}-01")
    distributed, proposed, pending, closed = (
        await repo.session.execute(
            select(
                func.sum(plan.total_income_minor).filter(
                    plan.status.in_(("applied", "modified_and_applied")),
                    plan.transfer_summary["as_of"].astext.between(
                        start.isoformat(), as_of.isoformat()
                    ),
                ),
                func.count().filter(plan.status == "proposed"),
                select(func.count())
                .select_from(raw_transactions)
                .where(
                    pending_review_operation(),
                    raw_transactions.c.tx_date.between(first, month_end(first)),
                )
                .scalar_subquery(),
                select(budget_periods.c.status)
                .where(budget_periods.c.year_month == month)
                .scalar_subquery(),
            ).where(plan.year_month == month)
        )
    ).one()
    lines = ledger_entries.c

    def total(condition):
        return func.coalesce(func.sum(lines.amount_minor).filter(condition), 0)

    saved, interest, goals, closing, spent = (
        await repo.session.execute(
            select(
                total(and_(EFFECT == "savings_in", lines.allocation_plan_id.is_not(None))),
                total(
                    and_(
                        EFFECT == "passive_income",
                        raw_transactions.c.account_to_id == savings_id,
                        raw_transactions.c.account_to_id.is_not(None),
                    )
                ),
                total(and_(lines.one_off_goal_id.is_not(None), EFFECT.in_(("expense", "refund")))),
                total(
                    and_(
                        EFFECT == "savings_in",
                        audit_log.c.action.in_(("close_month", "reconcile_closed_month")),
                    )
                ),
                total(EFFECT.in_(("expense", "refund"))),
            )
            .select_from(
                ledger_entries.join(audit_log, audit_log.c.id == lines.audit_log_id).outerjoin(
                    raw_transactions, raw_transactions.c.id == lines.raw_tx_id
                )
            )
            .where(
                lines.year_month == month, lines.audit_log_id > (baseline["id"] if baseline else 0)
            )
        )
    ).one()
    return {
        "start": start.isoformat(),
        "through": as_of.isoformat(),
        "income_minor": int(distributed or 0),
        "closed": closed == "closed",
        "pending_count": pending,
        "proposed_count": proposed,
        "saved_minor": int(saved),
        "interest_minor": int(interest),
        "goal_spent_minor": int(goals),
        "spent_minor": int(spent),
        "closing_minor": int(closing),
    }


async def _fund_history(repo):
    effect = func.coalesce(ledger_entries.c.projection_entry_type, ledger_entries.c.entry_type)
    result = await repo.session.execute(
        select(
            ledger_entries.c.id,
            ledger_entries.c.envelope_id,
            ledger_entries.c.raw_tx_id,
            ledger_entries.c.amount_minor,
            ledger_entries.c.entry_type,
            effect.label("effect"),
            ledger_entries.c.note.in_(("fund_goal_from_reserve", "return_goal_to_fund")).label(
                "goal_transfer"
            ),
            EFFECTIVE_DATE.label("date"),
        )
        .join(envelopes, ledger_entries.c.envelope_id == envelopes.c.id)
        .outerjoin(raw_transactions, ledger_entries.c.raw_tx_id == raw_transactions.c.id)
        .where(
            envelopes.c.layer == "sinking_fund",
            effect.in_(("expense", "refund", "allocation", "rollover_in", "rollover_out")),
        )
        .order_by(ledger_entries.c.id.desc())
        .limit(50)
    )
    return [
        {
            **row,
            "amount_minor": (
                -row["amount_minor"]
                if row["effect"] in ("expense", "refund")
                else row["amount_minor"]
            ),
            "date": row["date"].isoformat() if row["date"] else None,
        }
        for row in result.mappings()
    ]


async def budget_data(repo, month: str, as_of: date, *, configuration: bool = False) -> dict:
    at = date.fromisoformat(f"{month}-01")
    at = min(as_of, month_end(at)) if at <= as_of else at
    states = {
        (state.envelope_id, state.year_month): state for state in await read_states(repo, [month])
    }
    prior = await read_prior_rollover_balances(repo, month)
    definitions = await read_envelopes(repo, active_only=False)
    active = {row["id"]: row["is_active"] for row in await repo.rows(envelopes)}
    activity = await weekly_activity(repo, week_start(at), at)
    rows = []
    for envelope in definitions:
        state = state_for(states, envelope.id, month, envelope.monthly_plan_minor)
        if envelope.layer == "daily":
            state = replace(state, rollover_minor=0)
        week = (
            weekly_status(envelope, state, at, activity[envelope.id])
            if envelope.control_mode in WEEKLY_MODES
            else None
        )
        rows.append(
            {
                "id": envelope.id,
                "slug": envelope.slug,
                "name": envelope_display_name(envelope.slug, envelope.name),
                "description": ENVELOPE_DESCRIPTIONS.get(envelope.slug),
                "description_items": ENVELOPE_DESCRIPTION_ITEMS.get(envelope.slug, ()),
                "layer": envelope.layer,
                "monthly_plan_minor": envelope.monthly_plan_minor
                if configuration
                else state.plan_minor,
                "plan_snapshot_minor": state.plan_minor,
                "has_month_plan": (envelope.id, month) in states,
                "available_minor": state.available_minor
                + (prior.get(envelope.id, 0) if envelope.layer != "daily" else 0),
                "daily_balance_minor": daily_balance(state.allocated_minor, state.spent_minor),
                "allocated_minor": state.allocated_minor,
                "spent_minor": state.spent_minor,
                "due_day": envelope.due_day,
                "is_active": active[envelope.id],
                "control_mode": envelope.control_mode,
                "weekly_remaining_minor": (
                    week.effective_remaining_minor
                    if state.allocated_minor
                    else week.remaining_minor
                )
                if week
                else None,
                "week_end_date": week.week_end.isoformat() if week else None,
                "weekly_budget_minor": week.budget_minor if week else None,
                "weekly_spent_minor": week.spent_minor if week else None,
                "weekly_alert": week.alert if week else None,
                "fund_limit_minor": envelope.fund_limit_minor
                if envelope.layer == "sinking_fund"
                else None,
                "annual_target_minor": envelope.monthly_plan_minor * 12
                if envelope.layer == "sinking_fund"
                else None,
            }
        )
    bindings = defaultdict(list)
    grouped = defaultdict(list)
    for entry in await repo.rows(
        account_role_bindings,
        order_by=(account_role_bindings.c.account_id, account_role_bindings.c.role),
    ):
        bindings[entry["account_id"]].append(
            {"role": entry["role"], "is_primary": entry["is_primary"]}
        )
        grouped[entry["role"]].append(entry["account_id"])
    account_data = await repo.rows(accounts, order_by=(accounts.c.is_archived, accounts.c.id))
    account_fields = (
        "id",
        "title",
        "institution",
        "currency",
        "current_balance_minor",
        "is_archived",
        "is_active",
    )
    account_rows = [
        {**{name: row[name] for name in account_fields}, "bindings": bindings[row["id"]]}
        for row in account_data
    ]
    goal_totals = await goal_posting_breakdown(repo)
    goal_fields = (
        "id",
        "name",
        "target_month",
        "target_amount_minor",
        "status",
        "funding_mode",
        "preferred_day",
        "stage_day",
        "stage_percent",
    )
    goals = await repo.rows(
        one_off_goals,
        one_off_goals.c.status.in_(("active", "funded"))
        if configuration
        else one_off_goals.c.status != "cancelled",
        order_by=(one_off_goals.c.target_month, one_off_goals.c.priority, one_off_goals.c.id),
    )
    goal_rows = []
    for row in goals:
        if configuration or row["target_month"] == month:
            totals = goal_totals.get(row["id"], GoalPostingTotals())
            goal_rows.append(
                {
                    **{field: row[field] for field in goal_fields},
                    **asdict(totals),
                    "spent_minor": totals.spent_minor,
                }
            )
    snapshot = await read_cashflow_snapshot(repo, as_of)
    for adjustment in snapshot.bill_adjustments:
        if adjustment.installment == 0 and adjustment.year_month == month:
            for item in rows:
                if item["id"] == adjustment.envelope_id and item["slug"] == "health_fixed":
                    item["period_override_minor"] = item["plan_snapshot_minor"]
                    item["description"] = (
                        "В этом месяце один платёж. Дата ориентировочная, её можно перенести в календаре."
                    )
    reimbursement = snapshot.net_reimbursement_minor
    pending = snapshot.pending_reimbursement_minor
    next_income_date, next_income_name = await next_unconfirmed_income(repo, snapshot)
    savings = next(
        (
            row["current_balance_minor"]
            for row in account_rows
            if any(link["role"] == "savings" and link["is_primary"] for link in row["bindings"])
        ),
        None,
    )
    response = {
        **await _store_report(repo, month, at),
        "year_month": month,
        "savings_target_minor": savings_target_minor(),
        "week_end_date": budget_week_end(at).isoformat(),
        "month_end_date": month_end(at).isoformat(),
        "next_income_date": next_income_date.isoformat() if next_income_date else None,
        "next_income_name": next_income_name,
        "net_reimbursement_minor": reimbursement,
        "envelopes": rows,
        "goals": goal_rows,
        "pending_reimbursement_minor": pending,
        "savings_balance_minor": savings,
    }
    if not configuration and month <= month_key(as_of):
        result = await _month_result(repo, month, at, snapshot.role_accounts.get("savings"))
        if result["start"] <= result["through"]:
            response["month_result"] = result
    if configuration:
        future_singles = {
            (bill.year_month, bill.envelope_id)
            for bill in snapshot.bill_adjustments
            if bill.installment == 0 and bill.year_month > month
        }
        if future_singles:
            monthly = {
                item.id: item.monthly_plan_minor
                for item in snapshot.envelopes
                if item.slug == "health_fixed"
            }
            adjustments = defaultdict(int)
            for state in await read_states(repo, {key for key, _ in future_singles}):
                if (
                    state.year_month,
                    state.envelope_id,
                ) in future_singles and state.envelope_id in monthly:
                    adjustments[state.year_month] += monthly[state.envelope_id] - state.plan_minor
            response["forecast_adjustments"] = dict(adjustments)
        services = next((row for row in rows if row["slug"] == "subscriptions"), None)
        if services:
            baseline = await read_baseline(repo)
            start = date.fromisoformat(baseline["after_state"]["as_of"]) if baseline else date.min
            due = sum(
                bill.payment_due_minor
                for bill in bill_occurrences(snapshot, month_end(as_of))
                if bill.envelope.id == services["id"]
                and bill.year_month == month
                and bill.due_on >= start
            )
            services["service_reserve_minor"] = max(0, services["available_minor"] - due)
            services["future_reserve_minor"] = sum(
                max(0, item.available_minor)
                for item in snapshot.states
                if item.envelope_id == services["id"] and item.year_month > month
            )
        sync = await repo.get(sync_state, id=1)
        response["last_sync_at"] = sync["last_sync_at"] if sync else None
        response["sync_failed"] = bool(sync and sync["last_sync_status"] == "error")
        balance_audit = await audit_account_balances(
            repo, as_of, snapshot=snapshot, prior=prior, reimbursement=reimbursement
        )
        by_account = {item.account_id: item for item in balance_audit.accounts}
        for account in account_rows:
            check = by_account.get(account["id"])
            audit_data = asdict(check) if check is not None else None
            if audit_data is not None:
                del audit_data["component_details"]
            account["balance_audit"] = audit_data
            account["breakdown"] = check.breakdown() if check is not None else []
        source = income_sources.c
        sources = await repo.session.execute(
            select(source.id, source.name, source.expected_amount_minor, source.is_reliable)
            .where(source.is_active.is_(True))
            .order_by(source.expected_day, source.id)
        )
        planning_income = [dict(row) for row in sources.mappings()]
        totals = defaultdict(int)
        for entry in planning_income:
            totals[entry["is_reliable"]] += entry["expected_amount_minor"]
        savings_id = snapshot.role_accounts.get("savings")
        result = await _month_result(repo, month, as_of, savings_id)
        response["savings_curve"] = await _savings_curve(
            repo, savings_id, savings, date.fromisoformat(result["start"]), as_of
        )
        response.update(
            planning_income=planning_income,
            planned_expenses=[
                {
                    "date": expense.day.isoformat(),
                    "name": expense.name,
                    "amount_minor": expense.amount_minor,
                    "reserved_minor": snapshot.scheduled_expense_reserves.get(expense.key, 0),
                }
                for expense in snapshot.forecast_expenses
                if not expense.is_paid
            ],
            expected_reliable_income_minor=int(totals.get(True, 0)),
            expected_optional_income_minor=int(totals.get(False, 0)),
            accounts=account_rows,
            balance_review_count=balance_audit.review_count,
            unverified_plan_count=balance_audit.unverified_plan_count,
            merchant_rules=[
                {field: row[field] for field in RULE_FIELDS}
                for row in await repo.rows(
                    merchant_rules,
                    merchant_rules.c.is_active.is_(True),
                    order_by=(merchant_rules.c.id,),
                )
            ],
            reimbursement_transfers=await reimbursement_transfers(
                repo,
                grouped,
                exact_only=not pending,
                include_reverse=reimbursement < 0
                or any(
                    item.mirror_discrepancy
                    and "daily" in item.components_minor
                    and item.difference_minor < 0
                    for item in balance_audit.accounts
                ),
            )
            if reimbursement or any(item.mirror_discrepancy for item in balance_audit.accounts)
            else [],
            month_result=result,
            fund_history=await _fund_history(repo),
        )
    return response


def _use_funding(lots, amount: int) -> date | None:
    covered_on = None
    while amount and lots:
        funded_on, cash = lots.popleft()
        used = min(amount, cash)
        amount -= used
        if used and funded_on is not None:
            covered_on = funded_on
        if cash > used:
            lots.appendleft((funded_on, cash - used))
    return covered_on


def timeline_data(
    snapshot,
    days: int,
    sources: dict[int, tuple[str, str | None]],
    balance: int,
    gateway_account_title: str,
    prior_rollover: dict[int, int] | None = None,
    *,
    gateway_account_institution: str | None = None,
    goal_names: dict[int, str] | None = None,
) -> dict:
    start = snapshot.as_of
    end = start + days * DAY
    definitions = {envelope.id: envelope for envelope in snapshot.envelopes}
    states = {(state.envelope_id, state.year_month): state for state in snapshot.states}
    month = month_key(start)
    prior_rollover = prior_rollover or {}
    forecast = projected_cashflow(snapshot, days=days, display=True, rollover_carry=prior_rollover)
    opening = forecast.points[0].opening_minor
    minimum_day = start if opening == forecast.minimum_minor else None
    minimum_event_name = None
    boundary_income = defaultdict(list)
    for income in snapshot.expected_income:
        if income.is_reliable and not income.is_confirmed and start <= income.date <= end:
            boundary_income[income.date].append(sources[income.source_id][0])
    boundaries = sorted({start, end + DAY, *boundary_income})
    windows = [
        {
            "start_date": left.isoformat(),
            "end_date": (right - DAY).isoformat(),
            "next_income_name": " + ".join(boundary_income[right])
            if right in boundary_income
            else None,
            "next_income_date": right.isoformat() if right in boundary_income else None,
            "events": [],
            "daily_reserve_minor": 0,
        }
        for left, right in pairwise(boundaries)
    ]
    lots = deque([(None, max(0, opening))])
    gap = None
    window_index = 0
    for point in forecast.points:
        while point.day >= boundaries[window_index + 1]:
            window_index += 1
        window = windows[window_index]
        running = point.opening_minor
        for event in point.events:
            before = running
            running += event.amount_minor
            covered_on = None
            if event.amount_minor < 0:
                covered_on = _use_funding(lots, -event.amount_minor)
            elif event.amount_minor > 0:
                remaining = event.amount_minor + min(0, before)
                if remaining > 0:
                    lots.append((point.day, remaining))
            if event.kind == "daily":
                if minimum_day is None and running == forecast.minimum_minor:
                    minimum_day, minimum_event_name = point.day, "Пополнение карты"
                window["daily_reserve_minor"] -= event.amount_minor
                continue
            if event.is_paid and event.due_on is not None and event.due_on < start:
                continue
            reserved_bill = event.fully_reserved
            if event.is_paid:
                status = "paid"
            elif event.kind == "income":
                status = "expected"
            elif running < 0:
                status = "shortfall"
            elif covered_on is not None and not reserved_bill:
                status = "covered_after_income"
            else:
                status = "covered"
            description_items = ()
            if event.kind == "income":
                name, description = sources[event.entity_id]
            elif event.kind == "mandatory":
                envelope = definitions[event.entity_id]
                name = envelope_display_name(envelope.slug, event.name or envelope.name)
                description = ENVELOPE_DESCRIPTIONS.get(envelope.slug)
                if envelope.slug == "health_fixed" and event.key.endswith(":0"):
                    name = "Здоровье"
                    description = (
                        "Один платёж в этом месяце. Дата ориентировочная, её можно перенести."
                    )
                description_items = ENVELOPE_DESCRIPTION_ITEMS.get(envelope.slug, ())
            elif event.kind == "credit_card_payoff":
                name = event.name
                description = "Погашение из ближайшего поступления."
            else:
                name = event.name
                description = None
            if minimum_day is None and running == forecast.minimum_minor:
                minimum_day, minimum_event_name = point.day, name
            window["events"].append(
                {
                    "id": event.key,
                    "date": point.day.isoformat(),
                    "due_on": event.due_on.isoformat() if event.due_on else None,
                    "overdue": bool(event.due_on and event.due_on < start and not event.is_paid),
                    "name": name,
                    "description": description,
                    "description_items": description_items,
                    "amount_minor": event.scheduled_minor
                    if event.kind == "income"
                    else -event.scheduled_minor,
                    "kind": {"mandatory": "bill", "credit_card_payoff": "expense"}.get(
                        event.kind, event.kind
                    ),
                    "status": status,
                    "balance_minor": running,
                    "reliable": event.is_reliable,
                    "covered_on": covered_on.isoformat()
                    if covered_on is not None and not (reserved_bill and status == "covered")
                    else None,
                    "paid": event.is_paid,
                    "fully_reserved": reserved_bill,
                    "editable": not event.is_paid and event.kind != "credit_card_payoff",
                }
            )
        if gap is None and point.minimum_minor < 0:
            gap = {"date": point.day.isoformat(), "amount_minor": -point.minimum_minor}
        window["ending_balance_minor"] = point.closing_minor
    gateway = snapshot.role_accounts.get("gateway")
    reserved_items = []
    if gateway is not None:
        if gateway == snapshot.role_accounts.get("sinking_funds"):
            reserved_items.extend(
                {
                    "name": (goal_names or {}).get(goal.id, "Разовая цель"),
                    "amount_minor": goal.available_minor,
                }
                for goal in snapshot.goals
                if goal.available_minor > 0
            )
        for envelope in snapshot.envelopes:
            if snapshot.role_accounts.get(envelope.account_role) != gateway:
                continue
            if envelope.layer != "sinking_fund" and not (
                envelope.layer == "mandatory" and envelope.rollover
            ):
                continue
            state = state_for(states, envelope.id, month, envelope.monthly_plan_minor)
            amount = max(0, state.available_minor + prior_rollover.get(envelope.id, 0))
            amount += sum(
                max(0, future.available_minor)
                for future in snapshot.states
                if future.envelope_id == envelope.id and future.year_month > month
            )
            if amount > 0:
                reserved_items.append(
                    {
                        "name": envelope_display_name(envelope.slug, envelope.name),
                        "amount_minor": amount,
                    }
                )
    return {
        "as_of": start.isoformat(),
        "through": end.isoformat(),
        "gateway_balance_minor": balance,
        "gateway_account_title": gateway_account_title,
        "gateway_account_institution": gateway_account_institution,
        "gateway_reserved_minor": sum(item["amount_minor"] for item in reserved_items),
        "gateway_reserved_items": reserved_items,
        "available_gateway_minor": opening,
        "minimum_balance_minor": forecast.minimum_minor,
        "minimum_balance_date": minimum_day.isoformat() if minimum_day else None,
        "minimum_balance_event_name": minimum_event_name,
        "daily_monthly_budget_minor": sum(
            state_for(states, envelope.id, month, envelope.monthly_plan_minor).plan_minor
            for envelope in snapshot.envelopes
            if envelope.layer == "daily"
        ),
        "first_gap": gap,
        "windows": windows,
    }


async def timeline_response(repo, as_of: date, days: int) -> dict:
    snapshot = await read_cashflow_snapshot(repo, as_of, days=days)
    sources = {
        row["id"]: (row["name"], INCOME_DESCRIPTIONS.get(row["slug"]))
        for row in await repo.rows(income_sources)
    }
    gateway_id = snapshot.role_accounts.get("gateway")
    gateway = await repo.get(accounts, id=gateway_id) if gateway_id is not None else None
    title = gateway["title"] if gateway else ""
    bank = gateway["institution"] if gateway else None
    goal_ids = {goal.id for goal in snapshot.goals if goal.available_minor > 0}
    goal_names = {}
    if (
        goal_ids
        and gateway is not None
        and gateway_id == snapshot.role_accounts.get("sinking_funds")
    ):
        goal_names = {
            row["id"]: row["name"]
            for row in await repo.rows(one_off_goals, one_off_goals.c.id.in_(goal_ids))
        }
    response = timeline_data(
        snapshot,
        days,
        sources,
        gateway["current_balance_minor"] if gateway else 0,
        " · ".join(filter(None, (title.strip() or "Шлюз + Фонды", bank))),
        await read_prior_rollover_balances(repo, month_key(as_of)),
        gateway_account_institution=bank,
        goal_names=goal_names,
    )
    response["pending_review_count"] = await _pending_review_count(repo)
    response["net_reimbursement_minor"] = await net_reimbursement(repo)
    return response


def _impact(before, after, days: int, *, through: date, daily_purchase=None) -> dict:
    left = projected_cashflow(before, days=days, display=True)
    right = projected_cashflow(after, days=days, display=True, daily_purchase=daily_purchase)
    projection_day = min(through, right.points[-1].day)
    index = (projection_day - before.as_of).days
    return {
        "forecast_through": projection_day.isoformat(),
        "baseline_minimum_minor": left.minimum_minor,
        "projected_minimum_minor": right.minimum_minor,
        "baseline_gap_minor": left.gap_minor,
        "projected_gap_minor": right.gap_minor,
        "projected_savings_change_minor": (
            max(0, right.points[index].closing_minor) - max(0, left.points[index].closing_minor)
        ),
    }


async def budget_version(repo, today: date) -> str:
    last_change = await repo.session.scalar(select(func.coalesce(func.max(audit_log.c.id), 0)))
    return f"{today.isoformat()}:{last_change}"


class BudgetReadService:
    def __init__(self, db, today: Callable[[], date] | None = None):
        self.db = db
        self.today = today or (lambda: today_in(configured_timezone()))

    async def snapshot(self, year_month: str | None = None) -> dict:
        as_of = self.today()
        async with self.db.transaction() as repo:
            await repo.session.execute(READ_ONLY)
            return await budget_data(repo, year_month or month_key(as_of), as_of)

    async def preview(self, previous=None):
        as_of = self.today()
        async with self.db.transaction() as repo:
            await repo.session.execute(READ_ONLY)
            version = await budget_version(repo, as_of)
            sync = await repo.get(sync_state, id=1)
            key = (version, sync and sync["last_sync_at"], sync and sync["last_sync_status"])
            if key == previous:
                return None
            plan = await budget_data(repo, month_key(as_of), as_of, configuration=True)
            timeline = await timeline_response(repo, as_of, 45)
            plan["budget_version"] = timeline["budget_version"] = version
            return key, plan, timeline

    async def plan(self) -> dict:
        as_of = self.today()
        async with self.db.transaction() as repo:
            await repo.session.execute(READ_ONLY)
            data = await budget_data(repo, month_key(as_of), as_of, configuration=True)
            data["budget_version"] = await budget_version(repo, as_of)
            return data

    async def timeline(self, days: int = 45) -> dict:
        async with self.db.transaction() as repo:
            await repo.session.execute(READ_ONLY)
            today = self.today()
            data = await timeline_response(repo, today, days)
            data["budget_version"] = await budget_version(repo, today)
            return data

    async def simulate_expense(
        self, amount_minor: int, date: date, target_envelope_slug: str
    ) -> dict:
        if type(amount_minor) is not int or amount_minor <= 0:
            raise ValueError("Укажите положительную сумму в копейках")
        as_of = self.today()
        if not as_of <= date <= as_of + 90 * DAY:
            raise ValueError("Дата расхода должна быть в ближайшие 90 дней")
        days = max(45, (month_end(date) - as_of).days)
        month = month_key(date)
        async with self.db.transaction() as repo:
            await repo.session.execute(READ_ONLY)
            snapshot = await read_cashflow_snapshot(repo, as_of, days=days)
            envelope = next(
                (item for item in snapshot.envelopes if item.slug == target_envelope_slug), None
            )
            if envelope is None:
                raise ValueError("Активный конверт не найден")
            states = {(state.envelope_id, state.year_month): state for state in snapshot.states}
            state = state_for(states, envelope.id, month, envelope.monthly_plan_minor)
            prior = await read_prior_rollover_balances(repo, month)
            state = replace(state, rollover_minor=state.rollover_minor + prior.get(envelope.id, 0))
            changed = replace(state, spent_minor=state.spent_minor + amount_minor)
            purchase = (
                DailyPurchase(envelope.id, date, amount_minor)
                if envelope.layer == "daily"
                else None
            )
            uncovered = 0 if purchase else max(0, amount_minor - max(0, state.available_minor))
            expense = ForecastExpense("simulation", date, envelope.name, uncovered)
            modified = replace(
                snapshot,
                forecast_expenses=(*snapshot.forecast_expenses, expense)
                if uncovered
                else snapshot.forecast_expenses,
            )
            week = None
            if envelope.control_mode in WEEKLY_MODES:
                activity = await weekly_activity(repo, week_start(date), min(date, as_of))
                week = weekly_status(
                    envelope,
                    changed,
                    date,
                    [*activity[envelope.id], (date, amount_minor)],
                )
            return {
                "envelope_slug": target_envelope_slug,
                "envelope_available_before_minor": state.available_minor,
                "envelope_available_after_minor": changed.available_minor,
                "week_remaining_minor": week.effective_remaining_minor if week else None,
                "weekly_alert": week.alert if week else None,
                "pending_reimbursement_change_minor": amount_minor
                if envelope.layer == "sinking_fund"
                else 0,
                **_impact(
                    snapshot, modified, days, through=month_end(date), daily_purchase=purchase
                ),
            }

    async def simulate_income_change(
        self, income_slug: str, new_amount_minor: int, delay_days: int
    ) -> dict:
        if type(new_amount_minor) is not int or new_amount_minor < 0 or type(delay_days) is not int:
            raise ValueError("Укажите сумму в копейках и число дней")
        as_of = self.today()
        async with self.db.transaction() as repo:
            await repo.session.execute(READ_ONLY)
            source = await repo.get(income_sources, slug=income_slug, is_active=True)
            if source is None:
                raise ValueError("Активный источник дохода не найден")
            snapshot = await read_cashflow_snapshot(repo, as_of)
            income = min(
                (
                    item
                    for item in snapshot.expected_income
                    if (
                        item.source_id == source["id"]
                        and not item.is_confirmed
                        and item.date >= as_of
                    )
                ),
                key=lambda item: item.date,
                default=None,
            )
            if income is None:
                raise ValueError("У этого дохода нет предстоящего поступления")
            new_date = income.date + delay_days * DAY
            assumed = replace(
                income, date=max(as_of, new_date), amount_minor=new_amount_minor, is_reliable=True
            )
            modified = replace(
                snapshot,
                expected_income=tuple(
                    assumed if item == income else item for item in snapshot.expected_income
                ),
            )
            assumptions = {"baseline_includes_income": income.is_reliable}
            if not income.is_reliable:
                optional = replace(
                    snapshot,
                    expected_income=tuple(
                        replace(item, is_reliable=True) if item == income else item
                        for item in snapshot.expected_income
                    ),
                )
                comparison = _impact(optional, modified, 45, through=month_end(income.date))
                assumptions["savings_change_vs_receiving_optional_income_minor"] = comparison[
                    "projected_savings_change_minor"
                ]
            return {
                "income_slug": income_slug,
                "original_date": income.date.isoformat(),
                "assumed_date": assumed.date.isoformat(),
                "original_amount_minor": income.amount_minor,
                "assumed_amount_minor": new_amount_minor,
                **assumptions,
                **_impact(snapshot, modified, 45, through=month_end(income.date)),
            }
