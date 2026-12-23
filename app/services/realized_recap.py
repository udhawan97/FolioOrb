"""
Year-end realized-gains recap — group a portfolio's closed trades by calendar
year into a compact "what did I actually lock in this year?" summary.

Pure aggregation over stored ``RealizedTrade`` rows: no live quotes, no network,
no AI. The router queries the trades and hands them in, so this is trivially
unit-testable and can never lag or crash a request on external data.
"""
from __future__ import annotations

from decimal import Decimal, localcontext
import math

from app.services.cost_basis import SALE_PRECISION, has_average_cost, sale_cents, sale_decimal
from app.services.portfolio_valuation import require_finite_amounts


def _return_pct(gain: Decimal, basis: Decimal) -> float | None:
    """Use known, unrounded basis even when the displayed cents are zero."""
    if basis <= 0:
        return None
    percent = float(gain / basis * 100)
    return round(percent, 2) if math.isfinite(percent) else None


def _empty_summary() -> dict:
    return {
        "realized_gain": 0.0,
        "proceeds": 0.0,
        "cost_basis": 0.0,
        "return_pct": None,
        "trade_count": 0,
        "tickers": 0,
        "winners": 0,
        "losers": 0,
    }


def build_realized_recap(trades, year: int | None = None) -> dict:
    """Summarize realized trades, bucketed by the calendar year of each sale.

    ``trades``: iterable of objects carrying ``ticker``, ``shares_sold``,
    ``sale_price``, ``avg_cost``, ``realized_gain``, and ``created_at`` (a
    ``datetime``). Rows without a ``created_at`` are skipped — they can't be
    dated into a year.

    ``year``: the calendar year to detail. Defaults to the most recent year
    that has any trades. An unknown year falls back to that default too, so the
    caller never has to pre-validate it. Returns zeros/empties when there are no
    dated trades at all.
    """
    by_year: dict[int, list] = {}
    for trade in trades:
        created = getattr(trade, "created_at", None)
        if created is None:
            continue
        by_year.setdefault(created.year, []).append(trade)

    years = sorted(by_year.keys(), reverse=True)
    if not years:
        return {
            "years": [],
            "year": None,
            "summary": _empty_summary(),
            "by_ticker": [],
            "best": None,
            "worst": None,
        }

    selected = year if year in by_year else years[0]
    with localcontext(prec=SALE_PRECISION):
        return _year_recap(years, selected, by_year[selected])


def _year_recap(years, selected, rows) -> dict:
    """Sum the same independently rounded trade amounts as the annual CSV."""
    per_ticker: dict[str, dict] = {}
    missing_cost = set()
    for trade in rows:
        item = per_ticker.setdefault(trade.ticker, {
            "ticker": trade.ticker,
            "shares_sold": 0.0,
            "proceeds": Decimal(0),
            "cost_basis": Decimal(0),
            "raw_basis": Decimal(0),
            "realized_gain": Decimal(0),
            "trade_count": 0,
        })
        shares = sale_decimal(trade.shares_sold)
        item["shares_sold"] += float(shares)
        item["proceeds"] += sale_cents(shares * sale_decimal(trade.sale_price))
        if has_average_cost(trade.avg_cost):
            basis = shares * sale_decimal(trade.avg_cost)
            item["raw_basis"] += basis
            item["cost_basis"] += sale_cents(basis)
            item["realized_gain"] += sale_cents(sale_decimal(trade.realized_gain))
        else:
            missing_cost.add(trade.ticker)
        item["trade_count"] += 1

    by_ticker = list(per_ticker.values())
    total_gain = sum(item["realized_gain"] for item in by_ticker)
    total_proceeds = sum(item["proceeds"] for item in by_ticker)
    total_cost = sum(item["cost_basis"] for item in by_ticker)
    raw_basis = sum(item["raw_basis"] for item in by_ticker)
    require_finite_amounts(total_gain, total_proceeds, total_cost)
    for item in by_ticker:
        require_finite_amounts(item["shares_sold"], item["realized_gain"])
        item["return_pct"] = _return_pct(item["realized_gain"], item.pop("raw_basis"))
        item["shares_sold"] = round(item["shares_sold"], 2)
        for key in ("proceeds", "cost_basis", "realized_gain"):
            item[key] = float(item[key])
    # Sorted best-to-worst by realized P&L, so best = first, worst = last.
    by_ticker.sort(key=lambda i: i["realized_gain"], reverse=True)

    winners = sum(1 for i in by_ticker if i["realized_gain"] > 0)
    losers = sum(1 for i in by_ticker if i["realized_gain"] < 0)
    if missing_cost:
        winners = losers = None
        for item in by_ticker:
            if item["ticker"] in missing_cost:
                item["realized_gain"] = item["cost_basis"] = item["return_pct"] = None

    return {
        "years": years,
        "year": selected,
        "summary": {
            "realized_gain": None if missing_cost else float(total_gain),
            "proceeds": float(total_proceeds),
            "cost_basis": None if missing_cost else float(total_cost),
            "return_pct": None if missing_cost else _return_pct(total_gain, raw_basis),
            "trade_count": len(rows),
            "tickers": len(by_ticker),
            "winners": winners,
            "losers": losers,
        },
        # best only if there's an actual gainer; worst only if an actual loser.
        "best": by_ticker[0] if winners else None,
        "worst": by_ticker[-1] if losers else None,
        "by_ticker": by_ticker,
    }
