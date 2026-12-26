from decimal import ROUND_HALF_UP, Decimal


def to_minor(value: Decimal | str | int) -> int:
    if type(value) not in (Decimal, str, int):
        raise TypeError("Money must be Decimal, an integer or a decimal string")
    decimal = Decimal(value)
    if not decimal.is_finite():
        raise ValueError("Non-finite monetary value")
    return int((decimal * 100).to_integral_value(rounding=ROUND_HALF_UP))


def round_ratio(numerator: int, denominator: int, quantum: int = 1) -> int:
    if any(type(value) is not int for value in (numerator, denominator, quantum)):
        raise TypeError("Monetary ratios require integer values")
    if denominator <= 0 or quantum <= 0:
        raise ValueError("Denominator and quantum must be positive")
    scale = denominator * quantum
    units, remainder = divmod(abs(numerator), scale)
    amount = (units + int(2 * remainder >= scale)) * quantum
    return amount if numerator >= 0 else -amount
