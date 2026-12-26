from datetime import date
from decimal import Decimal

from app.domain.classifier import (
    ClassificationPipeline,
    HistoryExample,
    MerchantRule,
    SystemRule,
    TransactionFacts,
    classify_system,
)


def test_interest_rule_takes_precedence_over_provider_expense_name():
    row = TransactionFacts(
        "income",
        date(2026, 11, 28),
        1_000,
        zenmoney_category="Cafe",
        account_to_id=2,
        original_payee=" Monthly   Interest ",
        to_roles=frozenset({"gateway"}),
    )
    heuristic = SystemRule(
        1,
        "interest",
        "passive_income",
        2,
        {"tx_type": "income", "comments_or_payees": ["monthly interest"]},
    )
    assert classify_system(row, [heuristic]) == heuristic
    assert ClassificationPipeline().predict(row, ()).envelope_id is None


def test_system_ignores_unknown_criteria_and_requires_both_tracked_for_internal_transfer():
    row = TransactionFacts(
        "transfer",
        date(2026, 11, 28),
        1_000,
        account_from_id=2,
        account_to_id=3,
        from_roles=frozenset({"gateway"}),
        to_roles=frozenset({"ignored"}),
    )
    internal = SystemRule(
        1, "transfer", "internal_transfer", criteria={"tx_type": "transfer", "both_tracked": True}
    )
    unknown = SystemRule(2, "other", "ignore", criteria={"misspelled": True})
    assert classify_system(row, [internal, unknown]) is None


def test_learned_rules_match_amount_and_day_but_require_opt_in_for_auto_approval():
    row = TransactionFacts("expense", date(2026, 11, 10), 90_000, payee=" City   Tickets ")
    stable = MerchantRule(
        2,
        "city tickets",
        "exact",
        7,
        min_amount_minor=85_000,
        max_amount_minor=95_000,
        min_day=9,
        max_day=11,
        confirmed_count=5,
    )
    other = MerchantRule(1, "city tickets", "contains", 2, min_day=14, auto_approve=True)
    pipeline = ClassificationPipeline()
    choice = pipeline.predict(row, (stable, other), (HistoryExample(9, "city tickets", 89_000),))
    assert (choice.envelope_id, choice.source, choice.alternatives, choice.auto_approve) == (
        7,
        "rule",
        (9,),
        False,
    )
    opted_in = MerchantRule(3, "city tickets", "exact", 7, auto_approve=True)
    assert pipeline.predict(row, (opted_in,)).auto_approve
    excluded = MerchantRule(4, "city", "contains", None, never_auto_approve=True)
    ambiguous = pipeline.predict(row, (opted_in, excluded))
    assert ambiguous.requires_llm and not ambiguous.auto_approve


def test_history_ranks_nearby_confirmed_payee_examples_only():
    row = TransactionFacts("expense", date(2026, 11, 10), 10_000, payee="Shop")
    history = (
        HistoryExample(2, "shop", 9_000),
        HistoryExample(2, "shop", 10_000),
        HistoryExample(3, "shop", 8_000),
        HistoryExample(4, "shop", 80_000),
        HistoryExample(1, "other", 10_000),
    )
    prediction = ClassificationPipeline().predict(row, (), history)
    assert (prediction.envelope_id, prediction.alternatives, prediction.confidence) == (
        2,
        (3,),
        Decimal(".667"),
    )
    assert prediction.requires_llm and not prediction.auto_approve
