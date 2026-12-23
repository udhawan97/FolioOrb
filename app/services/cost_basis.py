"""Shared cost rules for open positions, purchases and recorded sales."""
from decimal import Decimal, DecimalException, ROUND_HALF_UP


# A finite float's decimal representation spans exponents -324 to +308.
# Retain the smallest cost when subtracting from a large price and multiplying
# by up to 17 significant digits of quantity before rounding to cents.
SALE_PRECISION = 700


def has_average_cost(value: float | None) -> bool:
    """A stored zero is the sentinel for a missing average purchase price."""
    return value is not None and value > 0


def usd_amount(value: float) -> float:
    """Preserve a positive sub-cent price or basis so it cannot become the zero sentinel."""
    return value if 0 < value < 0.01 else round(value, 2)


def sale_decimal(value) -> Decimal:
    """Use the decimal representation of the stored or submitted unit facts."""
    try:
        number = Decimal(str(value if value is not None else 0))
    except (DecimalException, TypeError, ValueError) as exc:
        raise ValueError("Stored sale facts must be finite numbers") from exc
    if not number.is_finite():
        raise ValueError("Stored sale facts must be finite numbers")
    return number


def sale_cents(amount: Decimal) -> Decimal:
    """Round a completed dollar amount, keeping half-cent ties away from zero."""
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
