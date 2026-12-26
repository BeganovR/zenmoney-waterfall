import re
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from html import escape, unescape
from typing import Literal
from unicodedata import category, normalize
from zoneinfo import ZoneInfo

from app.application.timezone import configured_timezone
from app.domain.models import daily_balance
from app.domain.strategies.waterfall import REIMBURSEMENT_DEFICIT
from app.domain.weekly import budget_week_end, month_end

WIDTH = 35
CODE_WIDTH = 32
PRE_WIDTH = 38
MAX_MOBILE_LINE_CHARS = 34
SHORT_MONTHS = (
    "янв",
    "фев",
    "мар",
    "апр",
    "мая",
    "июн",
    "июл",
    "авг",
    "сен",
    "окт",
    "ноя",
    "дек",
)
MONTHS = (
    "ЯНВАРЬ",
    "ФЕВРАЛЬ",
    "МАРТ",
    "АПРЕЛЬ",
    "МАЙ",
    "ИЮНЬ",
    "ИЮЛЬ",
    "АВГУСТ",
    "СЕНТЯБРЬ",
    "ОКТЯБРЬ",
    "НОЯБРЬ",
    "ДЕКАБРЬ",
)
_SEPARATORS = str.maketrans({"\u00a0": " ", "\u202f": " "})
_SYMBOLS = frozenset("•·—█▓░▪│└━●○─✓×!→−₽%+()№/.,:;?&<>=@#*")
_EMOJI = re.compile(
    r"[\U0001f000-\U0001faff\u2300-\u23ff\u2600-\u27ff\u2b00-\u2bff\ufe0e\ufe0f\u20e3]"
)
_HTML_TAGS = re.compile(r"</?(?:b|i|code|pre|blockquote)>")
_DAILY_NAMES = {
    "groceries": "Продукты",
    "cafes": "Кафе",
    "lunch": "Обеды",
    "household": "Для дома",
    "leisure": "Досуг",
    "taxi_carshare": "Такси/каршеринг",
}
_DASHBOARD_NAMES = {
    "cafes": "Кафе",
    "lunch": "Обеды",
    "taxi_carshare": "Такси",
}
_DASHBOARD_ENVELOPE_ICONS = {
    "groceries": "🛒",
    "cafes": "☕",
    "lunch": "🍱",
    "household": "🐱",
    "leisure": "🎬",
    "taxi_carshare": "🚕",
}
_DASHBOARD_ICONS = frozenset(_DASHBOARD_ENVELOPE_ICONS.values())
_WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
_SHORT_AMOUNTS = (
    (15, "квд", "кв"),
    (12, "трлн", "т"),
    (9, "млрд", "мд"),
    (6, "млн", "м"),
    (3, "к", "к"),
)
_TIER_LAYERS = {
    "P0": "Обязательные счета",
    "P1": "Повседневные конверты",
    "P3": "Повседневные конверты",
    "P2": "Разовые цели",
    "P4": "Фонды редких трат",
    "P5": "Накопления",
}
_LAYER_LABELS = {
    "Погашение кредитки": "Кредитка",
    "Обязательные счета": "Счета",
    "Резерв под разовые расходы": "Разовые расходы",
    "Повседневные конверты": "Конверты",
    "Разовые цели": "Цели",
    "Фонды редких трат": "Фонды",
    "Накопления": "Накопления",
}
WATERFALL_LAYERS = tuple(_LAYER_LABELS)
_RETAINED_LABELS = {
    "Погашение кредитки": "На погашение кредитки",
    "Обязательные счета": "На обязательные счета",
    "Резерв под разовые расходы": "В резерв под разовые расходы",
    "Повседневные конверты": "На повседневные конверты",
    "Разовые цели": "На разовые цели",
    "Фонды редких трат": "В фонды редких трат",
    "Накопления": "В накопления",
    "Резерв": "В резерв",
}
_ROLE_LAYERS = {
    "credit_card_pool": "Погашение кредитки",
    "gateway": "Обязательные счета",
    "daily_card": "Повседневные конверты",
    "sinking_funds": "Фонды редких трат",
    "savings": "Накопления",
}
_CONTROLLER_ICONS = frozenset({"⚠️", "🔄", "⚖️", "⏳", "ℹ️", "↩️"})
_HtmlPart = tuple[
    Literal[
        "",
        "b",
        "i",
        "code",
        "pre",
        "icon",
        "space",
        "blockquote",
        "/blockquote",
        "b_nb",
        "i_nb",
        "i_packed",
        "nbspace",
    ],
    str,
]


def clean(value: object) -> str:
    text = normalize("NFC", str(value)).translate(_SEPARATORS)
    return " ".join(
        "".join(
            char if char in _SYMBOLS or not _EMOJI.fullmatch(char) else " "
            for char in text
            if category(char)[0] != "C" or char.isspace()
        ).split()
    )


def clipped(value: object, width: int) -> str:
    label = clean(value)
    if width <= 0:
        return ""
    return label if len(label) <= width else f"{label[: width - 1].rstrip()}…"


def formatted_text(value: str) -> str:
    return "\n".join(clean(line) for line in value.split("\n"))


@dataclass(frozen=True, slots=True)
class HtmlText:
    parts: tuple[_HtmlPart, ...]

    def __str__(self) -> str:
        return render_message(self)[0]


def html_heading(title: str, body: str = "") -> HtmlText:
    return HtmlText((("b", clean(title)), ("", f"\n{body}" if body else "")))


def visible_text(html: str) -> str:
    return unescape(_HTML_TAGS.sub("", html))


def _visible_len(html_text: str) -> int:
    text = unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", html_text))
    return sum(
        2 if _EMOJI.fullmatch(char) else 1
        for char in text
        if category(char)[0] != "M" and char != "\u200d"
    )


def render_message(
    content: str | HtmlText, *, redact: Callable[[str], str] = lambda text: text
) -> tuple[str, str]:
    parts = content.parts if isinstance(content, HtmlText) else (("", content),)
    cleaned = []
    for tag, value in parts:
        value = redact(value)
        if tag == "icon":
            value = value if value.removesuffix(" ") in _CONTROLLER_ICONS | _DASHBOARD_ICONS else ""
        elif tag in ("space", "nbspace"):
            value = "\u00a0" if tag == "nbspace" else " "
        elif tag == "code":
            line = value.split("\n", 1)[0]
            value = re.sub(r"[^ ]+", lambda match: clean(match[0]), line)[:CODE_WIDTH]
        elif tag == "pre":
            value = "\n".join(
                re.sub(r"[^ ]+", lambda match: clean(match[0]), line)[:PRE_WIDTH]
                for line in value.split("\n")
            )
        elif tag == "i_packed":
            tag = "i"
            value = "\u00a0".join(formatted_text(part) for part in value.split("\u00a0"))
        else:
            value = formatted_text(value)
            if tag in ("b_nb", "i_nb"):
                tag = tag[0]
                value = value.replace(" ", "\u00a0")
        cleaned.append((tag, value))

    truncated = sum(len(value) for _, value in cleaned) > 4000
    remaining = 3978 if truncated else 4000
    html = []
    plain = []
    in_block = False
    for tag, value in cleaned:
        if not remaining:
            break
        if tag in ("blockquote", "/blockquote"):
            html.append(f"<{tag}>")
            in_block = tag == "blockquote"
            continue
        value = value[:remaining]
        remaining -= len(value)
        if value:
            plain.append(value)
            escaped = escape(value, quote=False)
            html.append(
                f"<{tag}>{escaped}</{tag}>" if tag in ("b", "i", "code", "pre") else escaped
            )
    if in_block:
        html.append("</blockquote>")
    if truncated:
        html.append("\nСокращено")
        plain.append("\nСокращено")
    return "".join(html), "".join(plain)


def money(amount_minor: int, *, currency: bool = True, signed: bool = False) -> str:
    rubles, pennies = divmod(abs(amount_minor), 100)
    prefix = "−" if amount_minor < 0 else "+" if signed else ""
    amount = f"{prefix}{rubles:,}".replace(",", " ")
    if pennies:
        amount = f"{amount},{pennies:02}"
    return f"{amount} ₽" if currency else amount


def short_day(day: date) -> str:
    return f"{day.day} {SHORT_MONTHS[day.month - 1]}"


def relative_day(day: date, today: date) -> str:
    if day == today:
        return "сегодня"
    if day == today - timedelta(days=1):
        return "вчера"
    return short_day(day)


def _fitted_amount(amount: int, width: int) -> str:
    text = money(amount, currency=False)
    if len(text) <= width:
        return text
    ungrouped = text.replace(" ", "")
    for candidate in (ungrouped, text.partition(",")[0], ungrouped.partition(",")[0]):
        if len(candidate) <= width:
            return candidate
    sign = "−" if amount < 0 else ""
    for exponent, suffix, short_suffix in _SHORT_AMOUNTS:
        unit = 10**exponent
        if abs(amount) < 100 * unit:
            continue
        quantity = money(abs(amount) // unit, currency=False).replace(" ", "")
        whole = quantity.partition(",")[0]
        for candidate in (
            f"{sign}{quantity}{suffix}",
            f"{sign}{whole}{suffix}",
            f"{sign}{whole}{short_suffix}",
        ):
            if len(candidate) <= width:
                return candidate
    raise ValueError("Сумма не помещается в колонку")


def review_card(row: Mapping, *, today: date, title: str | None = None) -> HtmlText:
    direction, amount = {
        "income": ("Поступление", row["income_minor"]),
        "expense": ("Списание", row["outcome_minor"]),
        "transfer": ("Перевод", row["outcome_minor"]),
    }[row["tx_type"]]
    amount_text = money(amount, signed=direction == "Поступление")
    heading = title or f"{direction} · {amount_text}"
    day = relative_day(row["tx_date"], today)
    payee = row["payee"] or row["comment"] or "Без названия"
    detail = f"{clean(payee) or 'Операция'} · {day}"
    if row["is_hold"]:
        detail += " · в обработке"
    result = [f"{amount_text} · {detail}" if title else detail]
    if account_title := clean(row.get("account_title") or ""):
        result.append(f"Счёт: {account_title}")
    return html_heading(heading, "\n".join(result))


def _waterfall_layer(item: Mapping) -> str:
    if item.get("target_type") == "gap_reserve" and item["reason"].startswith("expense:"):
        return "Резерв под разовые расходы"
    if item.get("target_type") == "one_off_goal":
        return "Разовые цели"
    if item.get("target_type") == "credit_card_payoff":
        return "Погашение кредитки"
    return _ROLE_LAYERS.get(item.get("account_role")) or _TIER_LAYERS[item["priority_tier"]]


def _retained_breakdown(
    parts: Sequence[Mapping], items: Sequence[Mapping], summary: Mapping, spent: int
) -> dict[str, tuple[int, list[str]]]:
    diversions = dict(summary.get("credit_card_diverted_by_tier", {}))
    affected_roles: dict[str, set[str]] = {}
    for item in items:
        if (
            item.get("target_type") in {"envelope", "one_off_goal"}
            and item.get("reason") != REIMBURSEMENT_DEFICIT
        ):
            affected_roles.setdefault(item["priority_tier"], set()).add(item["account_role"])

    breakdown: dict[str, tuple[int, list[str]]] = {}

    def add(label: str, amount: int, title: str = "") -> None:
        if amount:
            total, names = breakdown.setdefault(label, (0, []))
            if title and title not in names:
                names.append(title)
            breakdown[label] = total + amount, names

    for part in parts:
        role = part["account_role"]
        remaining = part["amount_minor"]
        for item in items:
            if (
                not remaining
                or item.get("account_role") != role
                or item.get("reason") == REIMBURSEMENT_DEFICIT
            ):
                continue
            tier = item["priority_tier"]
            amount = item["amount_minor"]
            if item.get("target_type") in {"envelope", "one_off_goal"} and diversions.get(tier):
                if len(affected_roles[tier]) > 1:
                    break
                diverted = min(amount, diversions[tier])
                amount -= diverted
                diversions[tier] -= diverted
            if role == "daily_card":
                used = min(amount, spent)
                amount -= used
                spent -= used
            kept = min(remaining, amount)
            add(_waterfall_layer(item), kept, clean(item.get("display_name") or ""))
            remaining -= kept
        add(_ROLE_LAYERS.get(role, "Резерв"), remaining)
    return breakdown


def _shared_transfer_breakdowns(
    shared_id: int | None, transfers: Sequence[Mapping], items: Sequence[Mapping], summary: Mapping
) -> dict[int, dict[str, int]]:
    if shared_id is None:
        return {}
    incoming = {
        index: transfer
        for index, transfer in enumerate(transfers, start=1)
        if transfer["account_to_id"] == shared_id
    }
    if not incoming:
        return {}
    roles = {"gateway", "sinking_funds"}
    retained = dict.fromkeys(roles, 0)
    for part in summary["retained"]:
        if part["account_id"] == shared_id and part["account_role"] in roles:
            retained[part["account_role"]] += part["amount_minor"]
    diverted = dict(summary.get("credit_card_diverted_by_tier", {}))
    eligible = [
        item
        for item in items
        if item.get("target_type") in {"envelope", "one_off_goal"}
        and item.get("reason") != REIMBURSEMENT_DEFICIT
    ]
    if any(
        len({item["account_role"] for item in eligible if item["priority_tier"] == tier}) > 1
        and any(
            item["priority_tier"] == tier and item["account_role"] in roles for item in eligible
        )
        for tier, amount in diverted.items()
        if amount
    ):
        return {}

    outstanding: deque[tuple[str, int]] = deque()
    for item in items:
        role = item.get("account_role")
        if role not in roles or item.get("reason") == REIMBURSEMENT_DEFICIT:
            continue
        tier = item["priority_tier"]
        amount = item["amount_minor"]
        if item.get("target_type") in {"envelope", "one_off_goal"} and diverted.get(tier):
            offset = min(amount, diverted[tier])
            amount -= offset
            diverted[tier] -= offset
        kept = min(amount, retained[role])
        retained[role] -= kept
        if amount > kept:
            outstanding.append((_waterfall_layer(item), amount - kept))

    def netted(transfer: Mapping) -> int:
        return transfer.get("reimbursement_minor", 0) if transfer.get("reimbursement_netted") else 0

    if sum(amount for _, amount in outstanding) != sum(
        transfer["amount_minor"] + netted(transfer) for transfer in incoming.values()
    ):
        return {}

    def take(needed: int) -> dict[str, int]:
        breakdown: dict[str, int] = {}
        while needed:
            layer, amount = outstanding.popleft()
            used = min(needed, amount)
            breakdown[layer] = breakdown.get(layer, 0) + used
            needed -= used
            if amount > used:
                outstanding.appendleft((layer, amount - used))
        return breakdown

    breakdowns = {}
    for index, transfer in incoming.items():
        breakdowns[index] = take(transfer["amount_minor"])
        take(netted(transfer))
    return breakdowns


def waterfall_card(
    plan: Mapping,
    account_names: Mapping[int, str],
    receipt_names: Sequence[str],
    items: Sequence[Mapping] = (),
    *,
    already_on_gateway_minor: int = 0,
    pre_plan_daily_spent_minor: int = 0,
    daily_card_account_id: int | None = None,
    shared_account_id: int | None = None,
) -> HtmlText:
    summary = plan["transfer_summary"]
    day = short_day(date.fromisoformat(summary["as_of"]))
    heading = f"ПОСТУПЛЕНИЕ · {money(plan['total_income_minor'], signed=True)}"
    names = " + ".join(dict.fromkeys(filter(None, map(clean, receipt_names))))
    result: list[_HtmlPart] = [("b", heading), ("", f"\n{names} · {day}" if names else f"\n{day}")]
    if saved := sum(summary.get("passive_saved", {}).values()):
        result.append(
            ("", f"\nВ копилку ещё {money(saved)} из процентов и кешбэка. Уже учтено в переводах.")
        )
    if already_on_gateway_minor:
        result.append(("", f"\nУже учтено на счёте расходов: {money(already_on_gateway_minor)}"))
    totals = dict.fromkeys(WATERFALL_LAYERS, 0)
    for item in items:
        totals[_waterfall_layer(item)] += item["amount_minor"]
    transfers = [
        item for item in summary["transfers"] if item["account_from_id"] != item["account_to_id"]
    ]
    transfer_breakdowns = (
        {}
        if summary.get("passive_saved")
        else _shared_transfer_breakdowns(shared_account_id, transfers, items, summary)
    )
    daily_transfer = next(
        (
            index
            for index in range(len(transfers), 0, -1)
            if transfers[index - 1]["account_to_id"] == daily_card_account_id
        ),
        None,
    )
    if transfers:
        result.extend((("", "\n\n"), ("b", "Какие переводы сделать в банке")))
    for index, transfer in enumerate(transfers, start=1):
        source = account_names.get(transfer["account_from_id"], "Счёт")
        target = account_names.get(transfer["account_to_id"], "Счёт")
        gap = "\n" if index == 1 else "\n\n"
        result.extend(
            (
                ("", f"{gap}{index}. {clean(source)} → {clean(target)}\n"),
                ("b", money(transfer["amount_minor"])),
            )
        )
        if transfer.get("reimbursement_minor"):
            label = (
                "учтён встречный долг"
                if transfer.get("reimbursement_netted")
                else "из них возврат на карту"
            )
            result.append(("", f"\n{label} · {money(transfer['reimbursement_minor'])}"))
        breakdown = transfer_breakdowns.get(index, {})
        if len(breakdown) > 1 or breakdown.keys() & {
            "Разовые цели",
            "Фонды редких трат",
            "Резерв под разовые расходы",
        }:
            amounts = " · ".join(
                f"{label.lower()} {money(breakdown[layer])}"
                for layer, label in _LAYER_LABELS.items()
                if layer in breakdown
            )
            result.append(("", f"\nв т.ч. {amounts}"))
        if index == daily_transfer and pre_plan_daily_spent_minor:
            result.append(
                (
                    "",
                    (
                        f"\nуже потрачено до перевода: {money(pre_plan_daily_spent_minor)} "
                        f"(всего на конверты {money(totals['Повседневные конверты'])})"
                    ),
                )
            )
    if without_transfer := summary.get("reimbursement_without_transfer_minor", 0):
        result.append(("", f"\n\nВозврат на карту уже учтён · {money(without_transfer)}"))
    retained: dict[int, list[Mapping]] = {}
    for item in summary["retained"]:
        retained.setdefault(item["account_id"], []).append(item)
    if retained:
        result.extend((("", "\n\n"), ("b", "Оставить из поступления")))
    for index, (account, parts) in enumerate(retained.items()):
        gap = "\n" if index == 0 else "\n\n"
        total = sum(part["amount_minor"] for part in parts)
        result.append(("", f"{gap}{clean(account_names.get(account, 'Счёт'))} — {money(total)}"))
        breakdown = _retained_breakdown(parts, items, summary, pre_plan_daily_spent_minor)
        for label in (*WATERFALL_LAYERS, "Резерв"):
            if label not in breakdown:
                continue
            amount, titles = breakdown[label]
            suffix = f" ({', '.join(titles)})" if titles else ""
            line = (
                _RETAINED_LABELS[label]
                if len(breakdown) == 1 and label != "Резерв под разовые расходы"
                else f"• {label} · {money(amount)}"
            )
            result.append(("", f"\n{line}{suffix}"))
    prior_transfers = (plan.get("basis", {}).get("funding") or {}).get("transfers")
    if transfers or prior_transfers or already_on_gateway_minor or pre_plan_daily_spent_minor:
        result.extend(
            (("", "\n\n"), ("b", f"Итого по бюджету · {money(plan['total_income_minor'])}"))
        )
        amounts = " · ".join(
            f"{label} {money(totals[layer])}"
            for layer, label in _LAYER_LABELS.items()
            if totals[layer]
        )
        if amounts:
            result.append(("", f"\n{amounts}"))
    if checks := summary.get("checks"):
        result.append(("", "\n\nПроверено при расчёте: сумма дохода, цели и пределы фондов."))
        through = short_day(date.fromisoformat(checks["through"]))
        if checks["shortage_minor"]:
            result.append(
                ("b", f"\nНа счета по {through} не хватает {money(checks['shortage_minor'])}")
            )
        elif checks["due_count"]:
            result.append(("", f"\nСчета по {through} обеспечены планом."))
        else:
            result.append(("", f"\nНеоплаченных счетов по {through} нет."))
        if prior_transfers:
            result.append(
                ("", f"\nУчтено прошлых переводов: {len(prior_transfers)}. Не повторяйте их.")
            )
    return HtmlText(tuple(result))


def _whole_minor(amount: int) -> int:
    rounded = (abs(amount) + 50) // 100 * 100
    return -rounded if amount < 0 else rounded


def _dashboard_money(
    amount: int | None, *, currency: bool = True, max_chars: int | None = None
) -> str:
    if amount is None:
        return "—"
    rounded = _whole_minor(amount)
    if max_chars is None:
        return money(rounded, currency=currency)
    number = _fitted_amount(rounded, max_chars - (2 if currency else 0))
    return f"{number} ₽" if currency else number


def _dashboard_balance_line(label: str, amount: int | None) -> str:
    return f"{label} — {_dashboard_money(amount, max_chars=MAX_MOBILE_LINE_CHARS - len(label) - 3)}"


def _dashboard_income(view, last_day: date) -> date | None:
    day = view.next_income_date
    return day if day is not None and view.today <= day <= last_day else None


def _envelope_line(item, remaining: int, limit: int) -> list[_HtmlPart]:
    name = clean(_DASHBOARD_NAMES.get(item.slug, item.name))
    icon = _DASHBOARD_ENVELOPE_ICONS.get(item.slug)
    prefix: _HtmlPart = ("icon", icon + " ") if icon else ("", "•")
    amount = _dashboard_money(remaining, max_chars=11)
    period_limit = _dashboard_money(limit, currency=False, max_chars=10).replace(" ", "\u00a0")
    budget = f"из {period_limit}"
    head = f"{icon or '•'} "
    width = MAX_MOBILE_LINE_CHARS - _visible_len(f"{head} — {amount} {budget}")
    overrun = " · перерасход"
    suffix = overrun if remaining < 0 and len(name) + len(overrun) <= width else ""
    return [
        ("", "\n"),
        prefix,
        *((("space", ""),) if not icon else ()),
        ("", f"{clipped(name, width)} —"),
        ("space", ""),
        ("b_nb", amount),
        ("space", ""),
        ("i_packed", f"{budget}{suffix}"),
    ]


def _daily_block(view, next_income: date | None, last_day: date) -> list[_HtmlPart]:
    parts: list[_HtmlPart] = [
        ("", "\n\n"),
        ("b", _dashboard_balance_line("Повседневная карта", view.card_minor)),
    ]
    available = sum(daily_balance(item.allocated_minor, item.spent_minor) for item in view.daily)
    if view.net_reimbursement_minor < 0:
        balance = _dashboard_money(available, max_chars=22)
        reimbursement = _dashboard_money(-view.net_reimbursement_minor, max_chars=14)
        parts.extend(
            (("", "\n"), ("i", f"В конвертах {balance}\nЕщё {reimbursement} для Шлюза/целей"))
        )
    elif any(item.spent_minor > item.allocated_minor for item in view.daily):
        parts.extend(
            (("", "\n"), ("i", f"В конвертах {_dashboard_money(available, max_chars=22)}"))
        )
    weekly = [item for item in view.daily if item.week_budget_minor is not None]
    monthly = [item for item in view.daily if item.week_budget_minor is None]
    if weekly:
        day = view.week_end_date or budget_week_end(view.today)
        parts.extend(
            (("", "\n\n"), ("i", f"На неделю (по {_WEEKDAYS[day.weekday()]} {short_day(day)}):"))
        )
        for item in weekly:
            remaining = item.week_remaining_minor
            if remaining is None:
                remaining = item.week_budget_minor - (item.week_spent_minor or 0)
            parts.extend(_envelope_line(item, remaining, item.week_budget_minor))
    if monthly:
        income_period = next_income is not None and any(
            item.allocated_minor < item.plan_minor for item in monthly
        )
        label = f"До {short_day(next_income if income_period else last_day)}:"
        parts.extend((("", "\n\n"), ("i", label)))
        for item in monthly:
            limit = (item.allocated_minor or item.plan_minor) if income_period else item.plan_minor
            parts.extend(_envelope_line(item, item.allocated_minor - item.spent_minor, limit))
    return parts


def _bill_income_label(bill, next_income: date | None, *, compact: bool = False) -> str:
    day = bill.covered_on or next_income
    if day is None:
        return "с дохода"
    return f"с {day:%d.%m}" if compact else f"с {short_day(day)}"


def _fit_bill_line(
    day: date,
    name: str,
    amount_minor: int,
    status_text: str,
    max_chars: int = MAX_MOBILE_LINE_CHARS,
) -> str:
    status = clean(status_text).replace(" ", "\u00a0")
    width = max_chars - _visible_len(f"{day:%d.%m}  ·  {status}")
    amount = _dashboard_money(amount_minor, max_chars=width - 1).replace(" ", "\u00a0")
    name = clipped(name.replace("Спортзал №", "Спортзал "), width - _visible_len(amount))
    return f"{day:%d.%m} {name} · {amount} {status}"


def _bill_line(bill, next_income: date | None) -> list[_HtmlPart]:
    status = {
        "reserved": "✓",
        "covered": "✓",
        "waiting": _bill_income_label(bill, next_income, compact=True),
        "overdue": "просрочено",
        "shortfall": "не хватает",
    }[bill.status]
    label, tail = _fit_bill_line(bill.due, bill.name, bill.amount_minor, status).rsplit(" · ", 1)
    amount, status = tail.split(" ", 1)
    return [
        ("", f"\n{label} ·"),
        ("space", ""),
        ("b_nb", amount),
        ("space", ""),
        ("" if status == "✓" else "i_nb", status),
    ]


def _pack_inline_parts(
    parts: Sequence[str], sep: str = " · ", max_chars: int = MAX_MOBILE_LINE_CHARS
) -> list[str]:
    lines: list[str] = []
    line = ""
    for part in parts:
        candidate = f"{line}{sep}{part}" if line else part
        if line and _visible_len(candidate) + 2 > max_chars:
            lines.append(f"{line}\u00a0₽")
            line = part
        else:
            line = candidate
    if line:
        lines.append(f"{line}\u00a0₽")
    return lines


def _gateway_summary(view) -> list[str]:
    components = view.gateway_components_minor
    reimbursement = components.get("reimbursement", 0)
    rows = (
        ("цели", components.get("goals", 0)),
        ("счета", components.get("mandatory", 0)),
        ("без резерва", components.get("mandatory_unreserved", 0)),
        ("разовые", components.get("gap_reserve", 0)),
        ("фонды", components.get("funds", 0)),
        ("вернуть на карту" if reimbursement > 0 else "на карте", reimbursement),
        ("проценты", components.get("passive_income", 0)),
        ("поправка", components.get("adjustment", 0)),
    )
    amounts = [(label, rounded) for label, amount in rows if (rounded := _whole_minor(amount))]
    if view.gateway_minor is not None:
        difference = _whole_minor(view.gateway_minor) - sum(amount for _, amount in amounts)
        if difference:
            amounts.append(("разница", difference))
    parts = []
    for label, amount in amounts:
        number = money(amount, currency=False)
        label = clipped(label, MAX_MOBILE_LINE_CHARS - _visible_len(number) - 3)
        parts.append(f"{label} {number}".replace(" ", "\u00a0"))
    return [f"{line[:1].upper()}{line[1:]}" for line in _pack_inline_parts(parts)]


def _codex_expiry_action(expires_at: datetime | None, now: datetime) -> str | None:
    if expires_at is None or expires_at - now > timedelta(hours=48):
        return None
    if expires_at <= now:
        return "Токен Codex истёк — помощник не отвечает (обновить на сервере)"
    local = expires_at.astimezone(ZoneInfo(configured_timezone()))
    hours = (expires_at - now).total_seconds() / 3600
    left = "~2 дн." if hours > 36 else f"~{round(hours)} ч" if hours >= 1 else "меньше часа"
    return f"Обновить токен Codex до {short_day(local.date())} {local:%H:%M} (осталось {left})"


def _dashboard_actions(view, next_income: date | None, now: datetime) -> list[_HtmlPart]:
    actions: list[_HtmlPart] = []
    for bill in view.bills:
        if bill.status != "overdue" and bill.due > view.today + timedelta(days=3):
            continue
        status = {
            "reserved": "деньги на Шлюзе",
            "covered": "деньги на Шлюзе",
            "waiting": _bill_income_label(bill, next_income),
            "overdue": "просрочено",
            "shortfall": "не хватает",
        }[bill.status]
        actions.extend(
            (
                ("", f"\n• {short_day(bill.due)} — оплатить {bill.name},"),
                ("space", ""),
                ("b_nb", _dashboard_money(bill.amount_minor)),
                ("nbspace", ""),
                ("i_nb", f"({status})"),
            )
        )
    if view.review_count:
        actions.append(("", f"\n• Разобрать операций в чате: {view.review_count}"))
    net = view.net_reimbursement_minor
    discrepancies = [audit for audit in view.balance_audits if audit.status == "discrepancy"]
    urgent_shortfall = max(
        (
            bill.shortfall_minor
            for bill in view.bills
            if bill.status in {"shortfall", "overdue"}
            and (next_income is None or bill.due < next_income)
        ),
        default=0,
    )
    card = next(
        (
            item
            for item in discrepancies
            if "daily" in item.components_minor
            or item.title.casefold() == view.daily_card_title.casefold()
        ),
        None,
    )
    gateway = next(
        (
            item
            for item in discrepancies
            if "mandatory" in item.components_minor
            or item.title.casefold() == view.gateway_title.casefold()
        ),
        None,
    )
    if (
        card
        and gateway
        and card is not gateway
        and abs(card.difference_minor) > 500
        and abs(gateway.difference_minor) > 500
        and card.difference_minor * gateway.difference_minor < 0
    ):
        card_amount = money(_whole_minor(card.difference_minor), signed=True)
        gateway_amount = money(_whole_minor(gateway.difference_minor), signed=True)
        actions.extend(
            (
                ("", f"\n• Сверка: на Карте {card_amount}, на Шлюзе {gateway_amount} →"),
                ("space", ""),
                ("i", "проверить переводы"),
            )
        )
        discrepancies = [item for item in discrepancies if item not in (card, gateway)]
    elif net < 0 and urgent_shortfall and view.card_minor and view.card_minor > 0:
        amount = min(-net, urgent_shortfall, view.card_minor)
        actions.extend(
            (
                ("", "\n• Перевести"),
                ("space", ""),
                ("b", _dashboard_money(amount)),
                ("space", ""),
                ("", " с Карты на Шлюз — нужны на ближайшие счета"),
            )
        )
    elif net > 0 and view.card_minor is not None and view.card_minor < 300_000:
        actions.extend(
            (
                ("", "\n• Вернуть"),
                ("space", ""),
                ("b", _dashboard_money(net)),
                ("space", ""),
                ("", "со Шлюза на Карту"),
            )
        )
    for audit in discrepancies:
        difference = audit.difference_minor
        amount = _whole_minor(abs(difference)) if abs(difference) > 100 else abs(difference)
        title = clean(audit.title)
        daily = (
            "daily" in audit.components_minor
            or title.casefold() == clean(view.daily_card_title).casefold()
        )
        if audit.mirror_discrepancy and difference > 0:
            caption = "На Карте по сверке" if daily else f"На счёте «{title}» по сверке"
            action = "проверить перевод между счетами"
        elif difference < 0:
            caption = (
                "На Карте меньше, чем в конвертах, на"
                if daily
                else f"На счёте «{title}» не хватает"
            )
            action = "проверить сверку в Mini App"
        elif daily:
            caption = "На Карте лишние"
            action = "добавить в конверт в Mini App"
        else:
            caption = f"На счёте «{title}» лишние"
            action = "проверить в Mini App"
        if audit.related_operations:
            action = "проверить совпадение: " + audit.related_operations[0]
        actions.extend(
            (
                ("", f"\n• {caption}"),
                ("space", ""),
                ("b", money(amount, signed=difference > 0)),
                ("space", ""),
                ("", "→"),
                ("space", ""),
                ("i", action),
            )
        )
    if view.unverified_plan_count:
        actions.append(("", "\n• Проверить перевод по плану в Mini App"))
    if expiry := _codex_expiry_action(view.codex_token_expires_at, now):
        actions.append(("", f"\n• {expiry}"))
    return actions


def dashboard_card(view, *, now: datetime | None = None) -> HtmlText:
    last_day = view.month_end_date or month_end(view.today)
    next_income = _dashboard_income(view, last_day)
    if next_income is None:
        header = f"по {short_day(last_day)}"
    elif next_income == view.today:
        header = "сегодня доход"
    else:
        left = (next_income - view.today).days
        days = "дней"
        if not 11 <= left % 100 <= 14:
            days = {1: "день", 2: "дня", 3: "дня", 4: "дня"}.get(left % 10, days)
        source = {
            "аренда": "аренды",
            "аванс": "аванса",
            "стипендия": "стипендии",
            "зарплата (остаток)": "зарплаты",
        }.get(clean(view.next_income_name or "").lower())
        when = (
            f"до {source} ({short_day(next_income)})"
            if source
            else f"до дохода {short_day(next_income)}"
        )
        header = f"{left} {days} {when}"
    month = MONTHS[view.today.month - 1].capitalize()
    if (
        next_income
        and next_income > view.today
        and len(f"{month} · {header}") > MAX_MOBILE_LINE_CHARS
    ):
        header = f"{left} {days} до {source or 'дохода'} {next_income:%d.%m}"
        if len(f"{month} · {header}") > MAX_MOBILE_LINE_CHARS:
            header = f"до дохода {next_income:%d.%m}"
    parts: list[_HtmlPart] = [
        ("b", month),
        ("space", ""),
        ("", f"· {header}"),
    ]
    if actions := _dashboard_actions(view, view.next_income_date, now or datetime.now(UTC)):
        parts.extend(
            (
                ("", "\n\n"),
                ("blockquote", ""),
                ("b", "Что сделать"),
                *actions,
                ("/blockquote", ""),
            )
        )
    parts.extend(_daily_block(view, next_income, last_day))
    parts.extend((("", "\n\n"), ("b", _dashboard_balance_line("Шлюз", view.gateway_minor))))
    for line in _gateway_summary(view):
        parts.extend((("", "\n"), ("i_packed", line)))
    parts.extend((("", "\n"), ("b", _dashboard_balance_line("Накопления", view.savings_minor))))
    if view.bills:
        parts.extend((("", "\n\n"), ("b", "Ближайшие счета со Шлюза")))
        for bill in view.bills:
            parts.extend(_bill_line(bill, view.next_income_date))
    return HtmlText(tuple(parts))


def envelopes_card(plan: Mapping) -> HtmlText:
    bills = []
    funds = []
    daily = []
    for item in plan["envelopes"]:
        if not item["is_active"]:
            continue
        available = item["available_minor"]
        name = clean(item["name"])
        if item["layer"] == "mandatory" and available > 0:
            limit = item.get("plan_snapshot_minor", item["monthly_plan_minor"])
            partial = " · частично" if available < limit - item["spent_minor"] else ""
            bills.append(f"{name} · {money(available)}{partial}")
        elif item["layer"] == "sinking_fund":
            funds.append(f"{name} · {money(available)}")
        elif item["layer"] == "daily":
            amount = max(0, item["allocated_minor"] - item["spent_minor"])
            daily.append(f"{name} · {money(amount)}")

    goals = [
        f"{clean(goal['name'])} · {money(max(0, goal['funded_minor'] - goal['spent_minor']))}"
        for goal in plan["goals"]
        if goal["status"] in ("active", "funded")
    ]
    primary = {
        binding["role"]: account
        for account in plan["accounts"]
        if account["is_active"] and not account["is_archived"] and account["currency"] == "RUB"
        for binding in account["bindings"]
        if binding["is_primary"]
    }
    gateway = primary.get("gateway") or {}
    reserves = [
        f"{money(row['amount_minor'])}" + (f" · {clean(row['detail'])}" if row["detail"] else "")
        for row in gateway.get("breakdown", ())
        if row["label"] == "Резерв под разовые расходы"
    ]
    sections = (
        ("sinking_funds", "Шлюз + Фонды", "Разовые цели", goals, "Активных целей нет"),
        ("gateway", "Шлюз + Фонды", "Отложено на счета", bills, "Резервов пока нет"),
        ("sinking_funds", "Шлюз + Фонды", "Фонды редких трат", funds, "Активных фондов нет"),
        *(
            (("gateway", "Шлюз + Фонды", "Резерв под разовые расходы", reserves, ""),)
            if reserves
            else ()
        ),
        ("daily_card", "Повседневная карта", "Доступно по конвертам", daily, "Конвертов нет"),
    )
    grouped: dict[int | str, list[_HtmlPart]] = {}
    for role, fallback, section, lines, empty in sections:
        account = primary.get(role)
        key = account["id"] if account else fallback
        if key not in grouped:
            title = fallback
            if account is not None:
                name = clean(account["title"]) or fallback
                title = f"{name} · в банке {money(account['current_balance_minor'])}"
            grouped[key] = [("", "\n\n"), ("b", title)]
        grouped[key].append(("", f"\n{section}\n" + "\n".join(lines or [empty])))
    parts: list[_HtmlPart] = [("b", "Резервы и остатки")]
    for block in grouped.values():
        parts.extend(block)
    if savings := primary.get("savings"):
        name = clean(savings["title"]) or "Накопления"
        parts.extend(
            (("", "\n\n"), ("b", f"{name} · в банке {money(savings['current_balance_minor'])}"))
        )
    return HtmlText(tuple(parts))
