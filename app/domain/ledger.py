from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from app.domain.models import Envelope, EnvelopeState
from app.domain.weekly import DAY, month_end, month_key


@dataclass(frozen=True, slots=True)
class Posting:
    entry_type: str
    amount_minor: int
    envelope_id: int | None = None
    year_month: str | None = None
    reverses_entry_id: int | None = None
    projection_entry_type: str | None = None
    note: str | None = None
    goal_id: int | None = None


def is_reimbursable_envelope(layer: str, account_role: str) -> bool:
    return layer == "sinking_fund" or (layer == "mandatory" and account_role == "gateway")


def spend_postings(
    parts: Mapping[int, int],
    reimbursable_envelope_ids: Collection[int],
    *,
    is_daily_card: bool,
    gateway_paid_daily_ids: Collection[int] = (),
    is_refund: bool = False,
    year_month: str | None = None,
    goal_parts: Mapping[int, int] | None = None,
) -> tuple[Posting, ...]:
    targets = [
        (envelope, None, amount, envelope in reimbursable_envelope_ids)
        for envelope, amount in sorted(parts.items())
    ] + [(None, goal, amount, True) for goal, amount in sorted((goal_parts or {}).items())]
    if not targets or any(type(amount) is not int or amount <= 0 for _, _, amount, _ in targets):
        raise ValueError("Spending parts must be positive integer amounts")
    postings: list[Posting] = []
    kind = "refund" if is_refund else "expense"
    for envelope, goal, amount, reimbursable in targets:
        postings.append(
            Posting(kind, -amount if is_refund else amount, envelope, year_month, goal_id=goal)
        )
        if is_daily_card and reimbursable:
            if is_refund:
                postings.append(
                    Posting(
                        "adjustment",
                        -amount,
                        envelope,
                        year_month,
                        projection_entry_type="reimbursement_accrued",
                        goal_id=goal,
                    )
                )
            else:
                postings.append(
                    Posting("reimbursement_accrued", amount, envelope, year_month, goal_id=goal)
                )
        elif envelope in gateway_paid_daily_ids:
            postings.append(
                Posting(
                    "adjustment",
                    amount if is_refund else -amount,
                    envelope,
                    year_month,
                    projection_entry_type="reimbursement_accrued",
                    note="gateway_paid_daily",
                )
            )
    return tuple(postings)


def reverse_posting(entry_id: int, posting: Posting) -> Posting:
    if posting.entry_type == "reversal":
        raise ValueError("Reverse the replacement entry instead of its reversal")
    return Posting(
        "reversal",
        -posting.amount_minor,
        posting.envelope_id,
        posting.year_month,
        entry_id,
        posting.projection_entry_type or posting.entry_type,
        posting.note,
        posting.goal_id,
    )


def settle_reimbursement(
    outstanding_minor: int,
    amount_minor: int,
    *,
    year_month: str | None = None,
) -> Posting | None:
    if type(amount_minor) is not int or amount_minor <= 0:
        raise ValueError("A reimbursement requires a positive bank transfer")
    settled = min(max(0, outstanding_minor), amount_minor)
    return Posting("reimbursement_settled", -settled, year_month=year_month) if settled else None


def apportion[Target: (int, tuple[bool, int])](
    amount_minor: int, parts: Mapping[Target, int]
) -> dict[Target, int]:
    if type(amount_minor) is not int or amount_minor < 0:
        raise ValueError("A split total must use non-negative integer money")
    if not parts or any(type(weight) is not int or weight <= 0 for weight in parts.values()):
        raise ValueError("Split weights must be positive integers")
    total_weight = sum(parts.values())
    shares = {key: divmod(amount_minor * weight, total_weight) for key, weight in parts.items()}
    result = {key: shares[key][0] for key in sorted(shares)}
    leftover = amount_minor - sum(result.values())
    for key in sorted(shares, key=lambda key: (-shares[key][1], key))[:leftover]:
        result[key] += 1
    return result


def project_entries(postings: Iterable[Posting]) -> tuple[int, int, int, int]:
    allocated = spent = rollover = reimbursement = 0
    for posting in postings:
        kind = posting.projection_entry_type or posting.entry_type
        if kind in {"expense", "refund"}:
            spent += posting.amount_minor
        elif kind == "allocation":
            allocated += posting.amount_minor
        elif kind in {"rollover_in", "rollover_out"}:
            rollover += posting.amount_minor
        elif kind in {"reimbursement_accrued", "reimbursement_settled"}:
            reimbursement += posting.amount_minor
    return allocated, spent, rollover, reimbursement


@dataclass(frozen=True, slots=True)
class MonthClose:
    postings: tuple[Posting, ...]
    savings_by_role: Mapping[str, int]
    uncovered_daily_minor: int


def calculate_month_close(
    year_month: str,
    envelopes: Sequence[Envelope],
    states: Sequence[EnvelopeState],
) -> MonthClose:
    following = month_key(month_end(date.fromisoformat(f"{year_month}-01")) + DAY)
    config = {envelope.id: envelope for envelope in envelopes}
    postings: list[Posting] = []
    savings: dict[str, int] = defaultdict(int)
    daily: dict[str, list[tuple[int, int]]] = defaultdict(list)

    def carry(envelope: int, amount: int) -> None:
        if amount > 0:
            postings.append(Posting("rollover_out", -amount, envelope, year_month))
            postings.append(Posting("rollover_in", amount, envelope, following))
        elif amount < 0:
            postings.append(
                Posting(
                    "adjustment",
                    -amount,
                    envelope,
                    year_month,
                    projection_entry_type="rollover_out",
                )
            )
            postings.append(
                Posting(
                    "adjustment", amount, envelope, following, projection_entry_type="rollover_in"
                )
            )

    for state in sorted(states, key=lambda state: state.envelope_id):
        if state.year_month != year_month:
            continue
        envelope = config[state.envelope_id]
        amount = state.available_minor
        if envelope.rollover:
            carry(envelope.id, amount)
        elif envelope.layer == "daily":
            daily[envelope.account_role].append((envelope.id, amount))
        elif amount > 0:
            postings.append(Posting("rollover_out", -amount, envelope.id, year_month))
            savings[envelope.account_role] += amount
        else:
            carry(envelope.id, amount)

    uncovered = 0
    for role, amounts in daily.items():
        surplus = sum(amount for _, amount in amounts if amount > 0)
        for envelope_id, amount in amounts:
            if amount > 0:
                postings.append(Posting("rollover_out", -amount, envelope_id, year_month))
            elif amount < 0:
                covered = min(surplus, -amount)
                surplus -= covered
                remainder = amount + covered
                uncovered -= remainder
                if covered:
                    postings.append(
                        Posting(
                            "adjustment",
                            covered,
                            envelope_id,
                            year_month,
                            projection_entry_type="rollover_out",
                            note="covered_daily_deficit",
                        )
                    )
                carry(envelope_id, remainder)
        if surplus:
            savings[role] += surplus

    for role, amount in sorted(savings.items()):
        postings.append(Posting("savings_in", amount, year_month=year_month, note=role))
    return MonthClose(tuple(postings), dict(savings), uncovered)
