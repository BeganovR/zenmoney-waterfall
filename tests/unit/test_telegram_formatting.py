import re
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.budget_service import AccountBalanceAudit
from app.application.dashboard_service import DailyEnvelope, Dashboard, DashboardBill
from app.interfaces.telegram.audit import LoggedTelegram, TelegramAudit
from app.interfaces.telegram.formatting import (
    MAX_MOBILE_LINE_CHARS,
    HtmlText,
    _visible_len,
    dashboard_card,
    html_heading,
    render_message,
    review_card,
    short_day,
    visible_text,
    waterfall_card,
)
from app.interfaces.telegram.transport import AiogramTransport, Button, FakeTelegram

DATE = date(2026, 12, 7)
DAILY = (
    ("groceries", "Продукты"),
    ("cafes", "Кафе"),
    ("lunch", "Обеды"),
    ("household", "Для дома"),
    ("leisure", "Досуг"),
    ("taxi_carshare", "Такси"),
)


def test_visible_mobile_width_decodes_html_without_counting_markup():
    assert _visible_len('<b>🛒 &lt;</b> <span class="check">☑️</span>') == 7


def test_dashboard_shows_account_difference_or_unverified_plan_count():
    dashboard = Dashboard(DATE, "ВОДОПАД", None, None, None, (), (), 0, 0, 0, 0)
    card = AccountBalanceAudit(
        1, "Дебетовая", 14_125, 10_000, 4_125, "discrepancy", {"daily": 10_000}
    )
    gateway = AccountBalanceAudit(
        2, "Шлюз <Фонды>", 10_000, 10_075, -75, "discrepancy", {"mandatory": 10_075}
    )
    savings = AccountBalanceAudit(3, "Накопления", 12_000, 10_000, 2_000, "discrepancy", {})
    text = str(
        dashboard_card(
            replace(dashboard, balance_audits=(card, gateway, savings), unverified_plan_count=1)
        )
    )
    assert "<blockquote><b>Что сделать</b>" in text
    assert "На Карте лишние <b>+41 ₽</b> → <i>добавить в конверт в Mini App</i>" in text
    assert "На счёте «Шлюз &lt;Фонды&gt;» не хватает <b>0,75 ₽</b>" in text
    assert "→ <i>проверить сверку в Mini App</i>" in text
    assert "На счёте «Накопления» лишние <b>+20 ₽</b> → <i>проверить в Mini App</i>" in text
    assert "Проверить перевод по плану" in text

    mirror = replace(card, mirror_discrepancy=True)
    text = str(dashboard_card(replace(dashboard, balance_audits=(mirror,))))
    assert "На Карте по сверке <b>+41 ₽</b> → <i>проверить перевод между счетами</i>" in text
    assert "добавить в конверт" not in text

    awaiting_review = replace(card, status="pending_review")
    view = replace(dashboard, balance_audits=(awaiting_review,))
    assert "<blockquote>" not in str(dashboard_card(view))
    text = str(dashboard_card(replace(view, unverified_plan_count=1)))
    assert "Проверить перевод по плану в Mini App" in text


@pytest.mark.parametrize(
    ("hours", "message"),
    [(49, ""), (48, "осталось ~2 дн."), (24, "осталось ~24 ч"), (0, "Токен Codex истёк")],
)
def test_dashboard_codex_expiry(hours, message, monkeypatch):
    monkeypatch.setenv("ZENMONEY_TIMEZONE", "Europe/Moscow")
    now = datetime(2026, 12, 17, 17, 21, tzinfo=UTC)
    view = Dashboard(
        DATE,
        "ВОДОПАД",
        None,
        None,
        None,
        (),
        (),
        0,
        0,
        0,
        0,
        codex_token_expires_at=now + timedelta(hours=hours),
    )
    text = str(dashboard_card(view, now=now))
    assert ("<blockquote>" in text) == bool(message)
    assert message in text
    if hours == 48:
        assert "до 19 дек 20:21" in text


def test_dashboard_explains_money_on_the_card_for_gateway():
    view = Dashboard(
        DATE,
        "ВОДОПАД",
        2_125_000,
        None,
        None,
        (DailyEnvelope("Продукты", 2_200_000, 1_800_000, 0),),
        (),
        0,
        0,
        0,
        0,
        net_reimbursement_minor=-325_000,
    )
    text = str(dashboard_card(view))
    assert "<blockquote>" not in text
    assert "В конвертах 18 000 ₽\nЕщё 3 250 ₽ для Шлюза/целей" in text


def test_opposite_differences_are_one_task_and_negative_envelope_is_visible():
    view = Dashboard(
        DATE,
        "ВОДОПАД",
        1_000_000,
        850_000,
        None,
        (DailyEnvelope("Досуг", 137_100, 137_100, 187_100),),
        (),
        0,
        0,
        0,
        0,
        net_reimbursement_minor=-271_500,
        balance_audits=(
            AccountBalanceAudit(
                1, "Повседневная карта", 1_000_000, 1_102_000, -102_000, "discrepancy", {"daily": 0}
            ),
            AccountBalanceAudit(
                2, "Шлюз + Фонды", 850_000, 798_000, 52_000, "discrepancy", {"mandatory": 0}
            ),
        ),
    )
    text = visible_text(str(dashboard_card(view))).replace("\u00a0", " ")
    assert "Сверка: на Карте −1 020 ₽, на Шлюзе +520 ₽ → проверить переводы" in text
    assert "Досуг — −500 ₽" in text
    assert "выровнять" not in text


@pytest.mark.parametrize("reimbursement", [-175_000, 0, 175_000, 2**63 - 1])
@pytest.mark.parametrize("size", [2_145_000, 99_999_999, 2**63 - 1])
def test_dashboard_icons_and_typography(reimbursement, size):
    dashboard = Dashboard(
        DATE,
        "ВОДОПАД",
        -size,
        size,
        date(2026, 12, 18),
        tuple(
            DailyEnvelope(
                name=f"{label} 🛒",
                plan_minor=size,
                allocated_minor=size // 2,
                spent_minor=size * 2,
                slug=slug,
                week_budget_minor=size if index < 3 else None,
                week_remaining_minor=-size if index < 3 else None,
            )
            for index, (slug, label) in enumerate(DAILY)
        ),
        (
            DashboardBill("Счёт <pre> & 🔥", DATE, size, "overdue"),
            DashboardBill("Проездной", date(2026, 12, 11), 90_000, "reserved"),
            DashboardBill("Здоровье", date(2026, 12, 12), 130_000, "covered"),
            DashboardBill("Спортзал №1", date(2026, 12, 21), 250_000, "waiting"),
            DashboardBill("Связь", date(2026, 12, 24), 40_000, "covered"),
        ),
        size,
        max(0, reimbursement),
        -size,
        1234,
        net_reimbursement_minor=reimbursement,
        gateway_components_minor={"reimbursement": reimbursement},
    )
    original = str(dashboard_card(dashboard))
    assert " · <b>2\u00a0500\u00a0₽</b> <i>с\u00a018.12</i>" in original
    text = original.replace("\u00a0", " ")
    assert text.startswith("<b>Декабрь</b> · 11 дней до дохода 18 дек")
    assert text.count("<blockquote>") == text.count("</blockquote>") == 1
    assert "<pre>" not in text and "<code>" not in text
    assert not any(symbol in text for symbol in "█░▓━●○└")
    for icon in ("🛒", "☕", "🍱", "🐱", "🎬", "🚕"):
        assert text.count(icon) == 1
    assert not any(icon in text for icon in ("🔔", "💳", "🏦", "📅", "🔥"))
    assert "&lt;pre&gt; &amp;" in text
    assert ("для Шлюза/целей" in text) == (reimbursement < 0)
    if 0 < reimbursement < 2**63 - 1:
        assert "вернуть на карту" in text.lower()
    assert "\n\n<b>Ближайшие счета со Шлюза</b>" in text
    assert re.search(r"^07\.12 .* просрочено$", visible_text(text), re.MULTILINE)
    assert "11.12 Проездной · <b>900 ₽</b> ✓" in text
    assert "12.12 Здоровье · <b>1 300 ₽</b> ✓" in text
    assert "21.12 Спортзал 1 · <b>2 500 ₽</b> <i>с 18.12</i>" in text
    assert "24.12 Связь · <b>400 ₽</b> ✓" in text
    plain = visible_text(text)
    assert "Разобрать операций в чате: 1234" in plain
    assert ("со Шлюза на Карту" in plain) == (reimbursement > 0)
    assert "перевести на Шлюз или оплатить цель с Карты" not in plain
    outside_actions = re.sub(r"<blockquote>.*?</blockquote>", "", original, flags=re.DOTALL)
    assert all(_visible_len(line) <= MAX_MOBILE_LINE_CHARS for line in outside_actions.splitlines())


def test_dashboard_shows_actual_remaining_until_limit_dates():
    dashboard = Dashboard(
        today=date(2026, 12, 5),
        mode="ВОДОПАД",
        card_minor=23_467,
        gateway_minor=650_050,
        next_income=date(2026, 12, 18),
        daily=(
            DailyEnvelope(
                "Продукты",
                2_200_000,
                1_100_000,
                300_000,
                week_budget_minor=496_800,
                week_remaining_minor=247_700,
            ),
            DailyEnvelope(
                "Кафе", 600_000, 0, 145_000, week_budget_minor=135_500, week_remaining_minor=-9_500
            ),
            DailyEnvelope(
                "Обеды", 260_000, 0, 0, week_budget_minor=60_000, week_remaining_minor=60_000
            ),
            DailyEnvelope("Для дома", 700_000, 310_050, 210_000),
            DailyEnvelope("Досуг", 250_000, 0, 0),
            DailyEnvelope("Такси", 200_000, 0, 750_000),
        ),
        bills=(),
        funds_minor=0,
        reimbursement_minor=120_055,
        savings_minor=0,
        review_count=0,
        daily_card_title="Основная & карта",
        next_income_name="Аренда",
        gateway_components_minor={
            "goals": 2_000_000,
            "mandatory": 995_000,
            "gap_reserve": 45_050,
            "reimbursement": 120_055,
        },
        net_reimbursement_minor=120_055,
        week_end_date=date(2026, 12, 6),
        month_end_date=date(2026, 12, 31),
    )
    text = str(dashboard_card(dashboard)).replace("\u00a0", " ")
    assert text.startswith("<b>Декабрь</b> · 13 дней до аренды 18.12\n\n<blockquote>")
    assert "<b>Повседневная карта — 235 ₽</b>" in text
    assert "Цели 20 000 · счета 9 950 ₽" in text
    assert "Разовые 451 · вернуть на карту" not in text
    assert "Вернуть на карту 1 201 ₽" in text
    assert "фонды" not in text
    assert "Вернуть <b>1 201 ₽</b> со Шлюза на Карту" in text
    assert "<i>На неделю (по вс 6 дек):</i>" in text
    assert "\n\n<i>До 18 дек:</i>" in text
    for label, amount, limit in (
        ("Продукты", "2 477 ₽", "4 968"),
        ("Кафе", "−95 ₽", "1 355"),
        ("Обеды", "600 ₽", "600"),
        ("Для дома", "1 001 ₽", "3 101"),
        ("Досуг", "0 ₽", "2 500"),
        ("Такси", "−7 500 ₽", "2 000"),
    ):
        assert f"• {label} — <b>{amount}</b> <i>из {limit}</i>" in text
    assert "Разобрать операций" not in text
    assert "Счета со Шлюза" not in text
    fully_funded = replace(
        dashboard,
        daily=tuple(replace(item, allocated_minor=item.plan_minor) for item in dashboard.daily),
    )
    funded_text = str(dashboard_card(fully_funded)).replace("\u00a0", " ")
    assert "<i>До 31 дек:</i>" in funded_text
    assert "Для дома — <b>4 900 ₽</b> <i>из 7 000</i>" in funded_text


@pytest.mark.parametrize("difference", [0, 1200, -1200])
def test_dashboard_gateway_components_match_displayed_balance(difference):
    dashboard = Dashboard(
        DATE,
        "ВОДОПАД",
        0,
        2_970_100 + difference,
        None,
        (),
        (),
        0,
        0,
        0,
        0,
        gateway_components_minor={
            "goals": 2_000_000,
            "mandatory": 995_000,
            "mandatory_unreserved": -24_900,
            "funds": 0,
        },
    )
    html = str(dashboard_card(dashboard))
    text = html.replace("\u00a0", " ")
    assert "\n\n<b>Шлюз — " in text
    assert " ₽</i>\n<b>Накопления — 0 ₽</b>" in text
    assert "Цели 20 000 · счета 9 950 ₽" in text
    assert "Без резерва −249" in text
    assert "фонды" not in text
    assert ("разница" in text) == bool(difference)
    summary = html.split("<b>Шлюз — ", 1)[1].split("<b>Накопления", 1)[0].splitlines()[1:]
    amounts = re.findall(
        r" (−?\d[\d ]*)(?= · | ₽$)",
        "\n".join(map(visible_text, summary)).replace("\u00a0", " "),
        re.MULTILINE,
    )
    total = sum(int(item.replace(" ", "").replace("−", "-")) for item in amounts)
    assert total == 29_701 + difference // 100


@pytest.mark.parametrize(
    ("status", "marker"),
    [
        ("reserved", "✓"),
        ("waiting", "с\u00a018.12"),
        ("overdue", "просрочено"),
        ("shortfall", "не\u00a0хватает"),
    ],
)
@pytest.mark.parametrize("reimbursement", [-325_000, 325_000])
def test_dashboard_fits_mobile_lines_and_keeps_gateway_amounts_together(
    status, marker, reimbursement
):
    names = ("Регулярное здоровье", "Спортзал №2", "Связь", "Коммунальные платежи")
    components = {
        "goals": 12_500_000,
        "mandatory": 20_510_500,
        "funds": 317_000,
        "gap_reserve": 530_000,
        "mandatory_unreserved": -24_900,
        "reimbursement": reimbursement,
    }
    dashboard = Dashboard(
        DATE,
        "ВОДОПАД",
        12_500_000,
        sum(components.values()) - 22_700,
        date(2026, 12, 18),
        (
            DailyEnvelope(
                "Длинное название конверта с <тегом>",
                12_500_000,
                12_500_000,
                25_000_000,
                slug="groceries",
            ),
            DailyEnvelope("Another Extraordinarily Long Envelope", 5_915_000, 5_915_000, 0),
        ),
        tuple(DashboardBill(name, date(2026, 12, 21), 12_500_000, status) for name in names),
        317_000,
        max(0, reimbursement),
        12_500_000,
        0,
        net_reimbursement_minor=reimbursement,
        gateway_components_minor=components,
    )
    html = str(dashboard_card(dashboard))
    outside_actions = re.sub(r"<blockquote>.*?</blockquote>", "", html, flags=re.DOTALL)
    assert all(_visible_len(line) <= MAX_MOBILE_LINE_CHARS for line in outside_actions.splitlines())
    bill_lines = html.split("Ближайшие счета со Шлюза</b>\n")[1].splitlines()
    assert len(bill_lines) == len(names)
    for line in bill_lines:
        assert line.startswith("21.12 ")
        assert " · <b>125\u00a0000\u00a0₽</b> " in line
        assert visible_text(line).endswith(marker)
    for label_and_money in (
        "цели 125 000",
        "счета 205 105",
        "разовые 5 300",
        "фонды 3 170",
        "без резерва −249",
        "на карте −3 250" if reimbursement < 0 else "вернуть на карту 3 250",
        "разница −227",
    ):
        assert label_and_money.replace(" ", "\u00a0") in html.lower()


@pytest.mark.parametrize(
    ("income", "phrase"),
    [
        (None, "по 31 дек"),
        (date(2026, 12, 7), "сегодня доход"),
        (date(2026, 12, 8), "1 день до дохода 8 дек"),
        (date(2026, 12, 9), "2 дня до дохода 9 дек"),
        (date(2026, 12, 12), "5 дней до дохода 12 дек"),
    ],
)
def test_dashboard_income_heading(income, phrase):
    dashboard = Dashboard(DATE, "ВОДОПАД", 0, 0, income, (), (), 0, 0, 0, 0)
    assert str(dashboard_card(dashboard)).startswith(f"<b>Декабрь</b> · {phrase}\n")


def test_dashboard_suppresses_duplicate_balance_and_shows_urgent_shortfall():
    dashboard = Dashboard(
        DATE,
        "ВОДОПАД",
        10_005,
        0,
        date(2027, 1, 1),
        (DailyEnvelope("Досуг", 25_000, 15_000, 5_000),),
        (
            DashboardBill(
                "Здоровье", date(2026, 12, 9), 750_000, "shortfall", shortfall_minor=120_000
            ),
        ),
        0,
        0,
        0,
        0,
    )
    text = str(dashboard_card(dashboard)).replace("\u00a0", " ")
    assert text.startswith("<b>Декабрь</b> · по 31 дек\n")
    assert "В конвертах" not in text
    assert "9 дек — оплатить Здоровье, <b>7 500 ₽</b> <i>(не хватает)</i>" in text
    assert "09.12 Здоров… · <b>7 500 ₽</b> <i>не хватает</i>" in text


def test_renderer_closes_truncated_blockquote_and_escapes_italic_payload():
    html, plain = render_message(
        HtmlText((("blockquote", ""), ("i", "<приватно> & " + "а" * 4100), ("/blockquote", "")))
    )
    assert html.startswith("<blockquote><i>&lt;приватно&gt; &amp; ")
    assert html.endswith("</i></blockquote>\nСокращено")
    assert visible_text(html) == plain


def test_pre_clips_each_line_at_38_columns():
    line = "а" * 38
    rendered, plain = render_message(HtmlText((("pre", f"{line}!\n{line}"),)))
    assert rendered == f"<pre>{line}\n{line}</pre>"
    assert plain == f"{line}\n{line}"


def test_review_card_sanitizes_bank_text_and_prints_date_only():
    text = review_card(
        {
            "tx_type": "expense",
            "income_minor": 0,
            "outcome_minor": 142_000,
            "tx_date": date(2026, 12, 6),
            "payee": "☕ Перекрёсток <b> & 🛒",
            "account_title": "Карта <b> & 🛒",
            "comment": None,
            "tx_timestamp": "2026-12-06T18:42:00Z",
            "is_hold": True,
        },
        today=DATE,
    )
    assert str(text).splitlines() == [
        "<b>Списание · 1 420 ₽</b>",
        "Перекрёсток &lt;b&gt; &amp; · вчера · в обработке",
        "Счёт: Карта &lt;b&gt; &amp;",
    ]
    assert short_day(date(2026, 5, 2)) == "2 мая"


def test_waterfall_groups_shared_account_and_preserves_reimbursement():
    result = waterfall_card(
        {
            "total_income_minor": 6_500_000,
            "transfer_summary": {
                "as_of": "2026-12-02",
                "transfers": [
                    {
                        "account_from_id": 4,
                        "account_to_id": 1,
                        "amount_minor": 2_500_000,
                    },
                    {"account_from_id": 1, "account_to_id": 1, "amount_minor": 31_010},
                    {
                        "account_from_id": 1,
                        "account_to_id": 2,
                        "amount_minor": 1_600_000,
                        "reimbursement_minor": 175_000,
                    },
                ],
                "retained": [
                    {"account_id": 1, "account_role": "gateway", "amount_minor": 1_800_000},
                    {"account_id": 1, "account_role": "sinking_funds", "amount_minor": 500_000},
                ],
            },
        },
        {1: "Шлюз и фонды (Банк А)", 2: "Карта", 4: "Банк Б"},
        ("Стипендия", "Аванс"),
        tuple(
            {"priority_tier": tier, "amount_minor": amount, "account_role": role}
            for tier, amount, role in (
                ("P0", 1_800_000, "gateway"),
                ("P1", 800_000, "daily_card"),
                ("P3", 625_000, "daily_card"),
                ("P4", 500_000, "sinking_funds"),
                ("P5", 2_775_000, "savings"),
            )
        ),
    )
    assert (
        str(result)
        == """<b>ПОСТУПЛЕНИЕ · +65 000 ₽</b>
Стипендия + Аванс · 2 дек

<b>Какие переводы сделать в банке</b>
1. Банк Б → Шлюз и фонды (Банк А)
<b>25 000 ₽</b>

2. Шлюз и фонды (Банк А) → Карта
<b>16 000 ₽</b>
из них возврат на карту · 1 750 ₽

<b>Оставить из поступления</b>
Шлюз и фонды (Банк А) — 23 000 ₽
• Обязательные счета · 18 000 ₽
• Фонды редких трат · 5 000 ₽

<b>Итого по бюджету · 65 000 ₽</b>
Счета 18 000 ₽ · Конверты 14 250 ₽ · Фонды 5 000 ₽ · Накопления 27 750 ₽"""
    )


def test_waterfall_explains_the_net_card_transfer_and_names_retained_goals():
    items = [
        {
            "priority_tier": tier,
            "account_role": role,
            "target_type": kind,
            "amount_minor": amount,
            "display_name": title,
        }
        for tier, role, kind, amount, title in (
            ("P0", "credit_card_pool", "credit_card_payoff", 30_050, ""),
            ("P1", "daily_card", "envelope", 762_950, "Повседневные"),
            ("P2", "sinking_funds", "one_off_goal", 1_620_000, "Подарки друзьям"),
            ("P3", "gateway", "envelope", 80_000, "Сервисы"),
            ("P3", "gateway", "envelope", 7_000, "Связь & <Резерв>"),
        )
    ]
    card = waterfall_card(
        {
            "total_income_minor": 2_500_000,
            "transfer_summary": {
                "as_of": "2026-12-03",
                "transfers": [
                    {"account_from_id": 2, "account_to_id": 3, "amount_minor": 30_050},
                    {"account_from_id": 2, "account_to_id": 1, "amount_minor": 743_950},
                ],
                "retained": [
                    {"account_id": 2, "account_role": "sinking_funds", "amount_minor": 1_620_000},
                    {"account_id": 2, "account_role": "gateway", "amount_minor": 87_000},
                ],
            },
        },
        {
            1: "Повседневная карта · Банк А",
            2: "Шлюз + Фонды · Банк А",
            3: "Лимит (кредитка) · Банк В",
        },
        ("Стипендия",),
        items,
        already_on_gateway_minor=2_481_000,
        pre_plan_daily_spent_minor=19_000,
        daily_card_account_id=1,
    )
    assert (
        str(card)
        == """<b>ПОСТУПЛЕНИЕ · +25 000 ₽</b>
Стипендия · 3 дек
Уже учтено на счёте расходов: 24 810 ₽

<b>Какие переводы сделать в банке</b>
1. Шлюз + Фонды · Банк А → Лимит (кредитка) · Банк В
<b>300,50 ₽</b>

2. Шлюз + Фонды · Банк А → Повседневная карта · Банк А
<b>7 439,50 ₽</b>
уже потрачено до перевода: 190 ₽ (всего на конверты 7 629,50 ₽)

<b>Оставить из поступления</b>
Шлюз + Фонды · Банк А — 17 070 ₽
• Обязательные счета · 870 ₽ (Сервисы, Связь &amp; &lt;Резерв&gt;)
• Разовые цели · 16 200 ₽ (Подарки друзьям)

<b>Итого по бюджету · 25 000 ₽</b>
Кредитка 300,50 ₽ · Счета 870 ₽ · Конверты 7 629,50 ₽ · Цели 16 200 ₽"""
    )


def test_waterfall_without_bank_movements_only_shows_the_retained_account():
    card = waterfall_card(
        {
            "total_income_minor": 100_000,
            "transfer_summary": {
                "as_of": "2026-12-03",
                "transfers": [],
                "retained": [{"account_id": 2, "account_role": "gateway", "amount_minor": 100_000}],
            },
        },
        {2: "Шлюз"},
        (),
        (
            {
                "priority_tier": "P0",
                "account_role": "gateway",
                "target_type": "envelope",
                "amount_minor": 100_000,
                "display_name": "Связь",
            },
        ),
    )
    assert "Какие переводы сделать в банке" not in str(card)
    assert "Итого по бюджету" not in str(card)
    assert "Шлюз — 1 000 ₽\nНа обязательные счета (Связь)" in str(card)


def test_waterfall_names_the_scheduled_expense_in_the_retained_reserve():
    message = waterfall_card(
        {
            "total_income_minor": 500_000,
            "transfer_summary": {
                "as_of": "2026-12-05",
                "transfers": [],
                "retained": [
                    {"account_id": 2, "account_role": "gateway", "amount_minor": 500_000},
                ],
            },
        },
        {2: "Шлюз + Фонды"},
        (),
        (
            {
                "priority_tier": "P0",
                "account_role": "gateway",
                "target_type": "gap_reserve",
                "reason": "expense:restaurant",
                "amount_minor": 500_000,
                "display_name": "Ресторан",
            },
        ),
    )
    assert "• Резерв под разовые расходы · 5 000 ₽ (Ресторан)" in str(message)


def test_waterfall_retained_items_exclude_money_spent_or_diverted_to_credit():
    card = waterfall_card(
        {
            "total_income_minor": 10_000,
            "transfer_summary": {
                "as_of": "2026-12-03",
                "transfers": [{"account_from_id": 1, "account_to_id": 2, "amount_minor": 3_000}],
                "retained": [
                    {"account_id": 1, "account_role": "daily_card", "amount_minor": 5_000}
                ],
                "credit_card_diverted_by_tier": {"P1": 3_000},
            },
        },
        {1: "Повседневная карта", 2: "Кредитка"},
        (),
        tuple(
            {
                "priority_tier": "P1",
                "account_role": "daily_card",
                "target_type": "envelope",
                "amount_minor": 5_000,
                "display_name": title,
            }
            for title in ("Продукты", "Кафе")
        ),
        pre_plan_daily_spent_minor=2_000,
        daily_card_account_id=1,
    )
    assert "Повседневная карта — 50 ₽\nНа повседневные конверты (Кафе)" in str(card)
    assert "Продукты" not in str(card)
    assert "Итого по бюджету · 100 ₽</b>\nКонверты 100 ₽" in str(card)


def test_waterfall_explains_each_transfer_to_the_shared_account():
    text = str(
        waterfall_card(
            {
                "total_income_minor": 3_850_000,
                "transfer_summary": {
                    "as_of": "2026-12-04",
                    "transfers": [
                        {"account_from_id": 1, "account_to_id": 2, "amount_minor": 2_000_000},
                        {"account_from_id": 3, "account_to_id": 2, "amount_minor": 20_000},
                    ],
                    "retained": [
                        {"account_id": 1, "account_role": "daily_card", "amount_minor": 1_830_000},
                    ],
                },
            },
            {1: "Повседневная карта", 2: "Шлюз + Фонды", 3: "Банк Б"},
            ("Аванс",),
            [
                {"account_role": "gateway", "priority_tier": "P3", "amount_minor": 1_650_050},
                {
                    "account_role": "sinking_funds",
                    "priority_tier": "P2",
                    "target_type": "one_off_goal",
                    "amount_minor": 369_950,
                },
                {
                    "account_role": "daily_card",
                    "priority_tier": "P1",
                    "amount_minor": 1_830_000,
                    "display_name": "Продукты",
                },
            ],
            shared_account_id=2,
        )
    )
    assert "<b>20 000 ₽</b>\nв т.ч. счета 16 500,50 ₽ · цели 3 499,50 ₽" in text
    assert "<b>200 ₽</b>\nв т.ч. цели 200 ₽" in text
    assert "Повседневная карта — 18 300 ₽\nНа повседневные конверты (Продукты)" in text


def test_plain_reply_preserves_long_lines_and_escapes_html():
    plain = "Уточните, пожалуйста, как распределить оставшиеся 1 500 ₽?"
    html, text = render_message(f"{plain}\n\n<pre> & ответ 🐱 </pre>")
    assert html == f"{plain}\n\n&lt;pre&gt; &amp; ответ &lt;/pre&gt;"
    assert text == f"{plain}\n\n<pre> & ответ </pre>"
    assert visible_text(html) == text


def test_heading_is_redacted_before_escaping_and_truncation_keeps_tags_balanced():
    title = "<Секрет&>, " + "&" * 4100
    html, plain = render_message(
        html_heading(title), redact=lambda text: text.replace("<Секрет&>", "[скрыто]")
    )
    assert html.startswith("<b>[скрыто], &amp;")
    assert html.endswith("&amp;</b>\nСокращено")
    assert len(plain) <= 4000
    assert visible_text(html) == plain


@pytest.mark.asyncio
async def test_aiogram_send_and_edit_pass_through_safe_html():
    telegram = SimpleNamespace(message_id=2, model_dump=Mock(return_value={"message_id": 2}))
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=telegram),
        edit_message_text=AsyncMock(return_value=telegram),
    )
    transport = AiogramTransport(bot)
    html, _ = render_message(html_heading("Итог", "<pre> и &"))
    await transport.send(1, html, ())
    await transport.edit(1, 2, html, ())
    for method in (bot.send_message, bot.edit_message_text):
        assert method.await_args.kwargs["parse_mode"] == "HTML"
        assert method.await_args.kwargs["text"] == "<b>Итог</b>\n&lt;pre&gt; и &amp;"


@pytest.mark.asyncio
async def test_logged_telegram_records_plain_text_and_exact_sanitized_html():
    repo = SimpleNamespace(insert=AsyncMock(return_value={"id": 10}), update=AsyncMock())

    @asynccontextmanager
    async def transaction():
        yield repo

    transport = FakeTelegram()
    audit = TelegramAudit(SimpleNamespace(transaction=transaction), secrets=("<private&>",))
    client = LoggedTelegram(transport, audit)
    message = await client.send(
        1, html_heading("Заголовок ☕", "<pre> <private&>"), ((Button("Далее ⭐", "next"),),)
    )
    assert transport.messages[1, message][0] == "Заголовок\n<pre> [скрыто]"
    assert transport.messages[1, message][1][0][0].label == "Далее"
    assert transport.html_messages[1, message] == "<b>Заголовок</b>\n&lt;pre&gt; [скрыто]"
    assert repo.insert.await_args.kwargs["text_content"] == transport.messages[1, message][0]
    assert (
        repo.update.await_args.kwargs["raw_payload"]["request"]["text"]
        == transport.html_messages[1, message]
    )


@pytest.mark.parametrize("number", [0, 1, 2, 5, 11, 21])
def test_dashboard_shows_actions_only_for_nonempty_review_queue(number):
    dashboard = Dashboard(DATE, "ВОДОПАД", None, None, None, (), (), 0, 0, 0, number)
    text = str(dashboard_card(dashboard))
    if number:
        assert (
            f"<blockquote><b>Что сделать</b>\n• Разобрать операций в чате: {number}</blockquote>"
            in text
        )
    else:
        assert "<blockquote>" not in text


def test_plan_check_reports_shortfall_and_observed_transfer():
    summary = {
        "as_of": "2026-12-03",
        "transfers": [],
        "retained": [],
        "checks": {"through": "2026-12-18", "shortage_minor": 35000, "due_count": 2},
    }
    text = str(
        waterfall_card(
            {
                "total_income_minor": 20000,
                "transfer_summary": summary,
                "basis": {"funding": {"transfers": {"12": 20000}}},
            },
            {},
            (),
        )
    )
    assert "не хватает 350 ₽" in text and "обеспечены планом" not in text
    assert "Учтено прошлых переводов: 1" in text
