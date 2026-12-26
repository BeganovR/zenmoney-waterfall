import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal


def normalize_payee(value: str | None) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").casefold()
    return " ".join(normalized.split())


@dataclass(frozen=True, slots=True)
class TransactionFacts:
    tx_type: str
    tx_date: date
    amount_minor: int
    payee: str | None = None
    comment: str | None = None
    account_from_id: int | None = None
    account_to_id: int | None = None
    from_roles: frozenset[str] = frozenset()
    to_roles: frozenset[str] = frozenset()
    zenmoney_category: str | None = None
    merchant_id: str | None = None
    original_payee: str | None = None


@dataclass(frozen=True, slots=True)
class SystemRule:
    id: int
    rule_type: str
    action: str
    account_id: int | None = None
    criteria: Mapping[str, object] = field(default_factory=dict)
    priority: int = 100


def _tracked(roles: frozenset[str]) -> bool:
    return bool(roles) and "ignored" not in roles


def _exact_text_match(value: object, *texts: str) -> bool:
    if not isinstance(value, (list, tuple)):
        return False
    allowed = {normalize_payee(item) for item in value if isinstance(item, str) and item.strip()}
    return any(text in allowed for text in texts)


def _conditions(facts: TransactionFacts) -> Mapping[str, Callable[[object], bool]]:
    payee = normalize_payee(facts.payee)
    comment = normalize_payee(facts.comment)
    original_payee = normalize_payee(facts.original_payee)
    return {
        "tx_type": lambda value: facts.tx_type == value,
        "from_role": lambda value: value in facts.from_roles,
        "to_role": lambda value: value in facts.to_roles,
        "from_account_id": lambda value: facts.account_from_id == value,
        "to_account_id": lambda value: facts.account_to_id == value,
        "min_amount_minor": lambda value: facts.amount_minor >= value,
        "max_amount_minor": lambda value: facts.amount_minor <= value,
        "empty_payee": lambda value: (not payee) is value,
        "no_payee": lambda value: (not payee and not original_payee) is value,
        "comments": lambda value: _exact_text_match(value, comment),
        "payees": lambda value: _exact_text_match(value, payee),
        "comments_or_payees": lambda value: _exact_text_match(
            value, comment, payee, original_payee
        ),
        "payee_contains": lambda value: bool(value) and normalize_payee(value) in payee,
        "comment_contains": lambda value: bool(value) and normalize_payee(value) in comment,
        "text_contains": lambda value: (
            bool(value) and normalize_payee(value) in f"{payee} {comment}"
        ),
        "zenmoney_category": lambda value: facts.zenmoney_category == value,
        "merchant_id": lambda value: facts.merchant_id == value,
        "both_tracked": lambda value: (
            (_tracked(facts.from_roles) and _tracked(facts.to_roles)) is value
        ),
    }


def classify_system(facts: TransactionFacts, rules: Iterable[SystemRule]) -> SystemRule | None:
    conditions = _conditions(facts)
    accounts = {facts.account_from_id, facts.account_to_id}
    for rule in sorted(rules, key=lambda rule: (rule.priority, rule.id)):
        if rule.account_id is not None and rule.account_id not in accounts:
            continue
        filtering = {key: value for key, value in rule.criteria.items() if key != "envelope_id"}
        if not filtering:
            continue
        try:
            if all(
                key in conditions and conditions[key](value) for key, value in filtering.items()
            ):
                return rule
        except (TypeError, AttributeError):
            continue
    return None


def confident_income_match(facts: TransactionFacts, criteria: Mapping[str, object]) -> bool:
    identity = {"merchant_id", "comments", "payees", "comments_or_payees"}
    if not any(criteria.get(key) for key in identity):
        return False
    conditions = _conditions(facts)
    try:
        return all(key in conditions and conditions[key](value) for key, value in criteria.items())
    except (AttributeError, TypeError):
        return False


def requires_manual_merchant(
    merchant_id: str | None, category: str | None, metadata: Mapping[str, object]
) -> bool:
    if not merchant_id:
        return True
    references = metadata.get("_zenmoney_references")
    references = references if isinstance(references, Mapping) else {}
    category_labels = references.get("categoryLabels")
    labels = (
        category,
        metadata.get("merchantType"),
        metadata.get("counterpartyType"),
        metadata.get("operationType"),
        references.get("merchantType"),
        references.get("counterpartyType"),
        *(category_labels if isinstance(category_labels, (list, tuple)) else ()),
    )
    manual = ("marketplace", "маркетплейс", "p2p", "физлиц", "individual", "personal_transfer")
    return any(
        token in normalize_payee(label)
        for label in labels
        if isinstance(label, str)
        for token in manual
    )


@dataclass(frozen=True, slots=True)
class MerchantRule:
    id: int
    pattern: str
    match_type: str
    target_envelope_id: int | None
    action: str = "classify"
    min_amount_minor: int | None = None
    max_amount_minor: int | None = None
    min_day: int | None = None
    max_day: int | None = None
    auto_approve: bool = False
    never_auto_approve: bool = False
    confirmed_count: int = 0
    override_count: int = 0
    priority: int = 100

    def matches(self, facts: TransactionFacts) -> bool:
        payee = normalize_payee(facts.payee)
        if not payee or not self.pattern:
            return False
        if self.min_amount_minor is not None and facts.amount_minor < self.min_amount_minor:
            return False
        if self.max_amount_minor is not None and facts.amount_minor > self.max_amount_minor:
            return False
        if self.min_day is not None and facts.tx_date.day < self.min_day:
            return False
        if self.max_day is not None and facts.tx_date.day > self.max_day:
            return False
        if self.match_type == "exact":
            return payee == normalize_payee(self.pattern)
        if self.match_type == "contains":
            return normalize_payee(self.pattern) in payee
        if self.match_type == "regex":
            try:
                return re.search(self.pattern, payee, re.IGNORECASE) is not None
            except re.error:
                return False
        return False


@dataclass(frozen=True, slots=True)
class HistoryExample:
    envelope_id: int
    payee_normalized: str
    amount_minor: int


@dataclass(frozen=True, slots=True)
class Prediction:
    envelope_id: int | None
    source: str
    confidence: Decimal
    alternatives: tuple[int, ...]
    auto_approve: bool
    requires_llm: bool
    action: str = "classify"
    rule_id: int | None = None


class ClassificationPipeline:
    def predict(
        self,
        facts: TransactionFacts,
        rules: Iterable[MerchantRule],
        history: Iterable[HistoryExample] = (),
        *,
        allow_auto: bool = True,
    ) -> Prediction:
        payee = normalize_payee(facts.payee)
        distance = max(10_000, facts.amount_minor // 4)
        counts = Counter(
            event.envelope_id
            for event in history
            if payee
            and event.payee_normalized == payee
            and abs(event.amount_minor - facts.amount_minor) <= distance
        )
        ranked = sorted(counts, key=lambda envelope: (-counts[envelope], envelope))
        specificity = {"exact": 0, "contains": 1, "regex": 2}
        matches = sorted(
            (rule for rule in rules if rule.matches(facts)),
            key=lambda rule: (
                rule.priority,
                specificity[rule.match_type],
                not any(
                    limit is not None
                    for limit in (
                        rule.min_amount_minor,
                        rule.max_amount_minor,
                        rule.min_day,
                        rule.max_day,
                    )
                ),
                -(rule.confirmed_count - rule.override_count),
                -counts[rule.target_envelope_id],
                rule.id,
            ),
        )
        if matches:
            rule = matches[0]
            count = rule.confirmed_count + rule.override_count
            confidence = (
                (Decimal(rule.confirmed_count) / count).quantize(Decimal(".001"))
                if count
                else Decimal(1)
            )
            requires_llm = (
                not allow_auto
                or confidence < Decimal(".75")
                or any(match.never_auto_approve for match in matches)
            )
            auto = allow_auto and rule.auto_approve and not requires_llm
            alternatives = tuple(
                envelope for envelope in ranked if envelope != rule.target_envelope_id
            )[:3]
            return Prediction(
                rule.target_envelope_id,
                "rule",
                confidence,
                alternatives,
                auto,
                requires_llm,
                rule.action,
                rule.id,
            )
        if ranked:
            confidence = (Decimal(counts[ranked[0]]) / sum(counts.values())).quantize(
                Decimal(".001")
            )
            return Prediction(ranked[0], "history", confidence, tuple(ranked[1:4]), False, True)
        # The provider category remains available as a feature for a later suggestion.
        return Prediction(
            None, "zenmoney" if facts.zenmoney_category else "none", Decimal(0), (), False, True
        )
