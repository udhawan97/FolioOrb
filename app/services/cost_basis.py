"""Shared cost rules for open positions, purchases and recorded sales."""


def has_average_cost(value: float | None) -> bool:
    """A stored zero is the sentinel for a missing average purchase price."""
    return value is not None and value > 0


def usd_amount(value: float) -> float:
    """Preserve a positive sub-cent price or basis so it cannot become the zero sentinel."""
    return value if 0 < value < 0.01 else round(value, 2)
