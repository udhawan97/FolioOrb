"""Unknown cost must survive review, exports and attempted ledger writes."""

import csv
from datetime import datetime, timezone
from decimal import Decimal
import io
from zipfile import ZipFile

import pytest

from app.models import Holding, PortfolioSnapshot, RealizedTrade
from app.routers import portfolio
from app.services import (
    csv_confirmation,
    portfolio_briefing,
    portfolio_planning,
    portfolio_records,
    portfolio_review,
    portfolio_valuation,
    review_bundle,
    review_comparison,
)
from app.services.realized_sales import RealizedSaleLedger

API = "/api/portfolio"


def _quotes(tickers):
    return [{"ticker": ticker, "current_price": 15, "currency": "USD"} for ticker in tickers]


def _sale(ticker, cost, currency="USD"):
    return RealizedTrade(
        portfolio_id=1, ticker=ticker, shares_sold=1, sale_price=15,
        avg_cost=cost, realized_gain=15 - cost,
        sale_currency=currency, sale_price_source="manual_entry",
    )


def _csv_rows(payload):
    return list(csv.DictReader(io.StringIO(payload.decode("utf-8-sig"))))


@pytest.fixture(name="client")
def _client(api_client, monkeypatch):
    monkeypatch.setattr(portfolio_valuation, "get_portfolio_quotes", _quotes)
    monkeypatch.setattr(
        portfolio, "get_sale_quote", lambda _ticker: pytest.fail("Unexpected sale quote")
    )
    with api_client(portfolio.router) as client:
        yield client


def test_blank_csv_cost_keeps_prices_and_blocks_sales_until_separate_correction(
    db, client, monkeypatch
):
    monkeypatch.setattr(csv_confirmation, "store", csv_confirmation.PreviewStore())
    monkeypatch.setattr(portfolio, "validate_ticker_symbol", lambda _ticker: {"valid": True})
    raw = "ticker,shares,avg_cost,is_watchlist,hold_class,notes\nBLNK,2,,false,core,fictional\n"
    report = client.post(
        API + "/holdings/preview", files={"file": ("test.csv", raw, "text/csv")}
    ).json()
    payload = {
        "token": report["confirmation"]["token"], "normalized_digest": report["normalized_digest"]
    }
    assert client.post(API + "/holdings/confirm", json=payload).status_code == 200
    holding = db.query(Holding).one()
    url = f"{API}/holdings/{holding.id}"
    value = client.get(API + "/value").json()
    assert value["data_quality"] == "partial" and value["total_value"] == 30
    assert value["missing_cost_tickers"] == ["BLNK"] and not value["missing_tickers"]
    assert value["priced_position_count"] == value["expected_position_count"] == 1
    for key in ("total_return", "total_return_pct", "total_unrealized_gain",
                "total_cost_basis", "total_return_cost_basis"):
        assert value[key] is None
    assert value["realized_gain"] == 0 and value["unknown_cost_trade_count"] == 0
    row = value["holdings"][0]
    assert row["current_value"] == 30 and row["avg_cost"] == 0
    for key in ("cost_basis", "unrealized_gain", "unrealized_gain_pct", "total_return_pct"):
        assert row[key] is None

    for method, body in [
        ("PUT", {"shares": 1}), ("PUT", {"shares": 1, "sale_price": 15, "avg_cost": 10}),
        ("PUT", {"shares": 4, "avg_cost": 10}), ("DELETE", {}),
        ("DELETE", {"sale_price": 15, "sale_currency": "USD", "sale_price_source": "manual_entry"}),
    ]:
        denied = client.request(method, url, json=body)
        assert denied.status_code == 409
        assert denied.json()["detail"]["code"] == "cost_basis_required"
    assert holding.shares == 2 and holding.avg_cost == 0
    assert db.query(RealizedTrade).count() == db.query(PortfolioSnapshot).count() == 0
    with pytest.raises(ValueError, match="average cost"):
        portfolio_planning.rehearse_buy(db, 1, holding.id, Decimal(30), quote_loader=_quotes)
    with pytest.raises(portfolio_valuation.FinancialArithmeticError, match="average cost"):
        RealizedSaleLedger(db, 1, quote_loader=portfolio.get_sale_quote).stage_reduction(holding, 1)

    assert client.put(url, json={"avg_cost": 10}).status_code == 200
    assert client.put(url, json={"shares": 1, "sale_price": 15}).status_code == 200
    corrected = client.get(API + "/value").json()
    assert corrected["data_quality"] == "complete" and corrected["total_return"] == 10
    assert db.query(RealizedTrade).one().realized_gain == 5
    assert db.query(PortfolioSnapshot).one().total_return == 10


def test_positive_subcent_cost_survives_sale_and_correction(db, client):
    db.add(Holding(id=1, portfolio_id=1, ticker="TINY", shares=1001, avg_cost=0.004))
    db.commit()
    result = client.put(API + "/holdings/1", json={"shares": 1, "sale_price": 1})
    assert result.status_code == 200
    sale = db.query(RealizedTrade).one()
    assert sale.avg_cost == 0.004 and sale.realized_gain == 996
    assert client.patch(f"{API}/trades/{sale.id}", json={"avg_cost": 0.004}).status_code == 200
    fresh = client.get(API + "/value").json()
    assert fresh["total_cost_basis"] == 0.004 and fresh["data_quality"] == "complete"
    assert fresh["holdings"][0]["avg_cost"] == 0.004
    assert sale.avg_cost == 0.004 and sale.realized_gain == 996


@pytest.mark.parametrize(
    "cost,price,gain,corrected_price,corrected_gain",
    [
        (0.004, 0.008, "0.00", 0.006, "0.00"),
        (0.008, 0.004, "0.00", 0.00001, "-0.01"),
        (0.00001, 0.008, "0.01", 0.00002, "0.00"),
    ],
)
def test_csv_uses_recorded_gain_for_subcent_sale_and_correction(
    db, client, *, cost, price, gain, corrected_price, corrected_gain
):
    db.add_all([
        Holding(id=1, portfolio_id=1, ticker="TINY", shares=2, avg_cost=cost),
        _sale("OTHER", 10),
    ])
    db.commit()
    result = client.put(API + "/holdings/1", json={"shares": 1, "sale_price": price})
    assert result.status_code == 200
    sale = db.query(RealizedTrade).filter_by(ticker="TINY").one()

    def check_recap(expected_price, expected_gain):
        assert sale.sale_price == expected_price and sale.avg_cost == cost
        assert sale.realized_gain == float(expected_gain)
        annual = client.get(API + "/realized-summary").json()
        by_ticker = {item["ticker"]: item["realized_gain"] for item in annual["by_ticker"]}
        assert by_ticker["TINY"] == sale.realized_gain
        rows = _csv_rows(portfolio_records.build_realized_recap_csv(db, 1, annual["year"]))
        detail = next(row for row in rows if row["ticker"] == "TINY")
        assert detail["realized_gain_usd"] == expected_gain
        assert "rounded independently" in detail["limitations"]
        assert "Gains use recorded values" in detail["limitations"]
        assert float(detail["sale_price_usd"]) == expected_price
        assert float(detail["average_cost_usd"]) == cost
        total = sum(Decimal(row["realized_gain_usd"]) for row in rows[:-1])
        assert Decimal(rows[-1]["realized_gain_usd"]) == total
        assert total == Decimal(str(annual["summary"]["realized_gain"]))

    check_recap(price, gain)
    result = client.patch(f"{API}/trades/{sale.id}", json={"sale_price": corrected_price})
    assert result.status_code == 200
    check_recap(corrected_price, corrected_gain)


@pytest.mark.parametrize("cost,price", [(0.00001, 0.00006), (0.00006, 0.00001)])
def test_csv_preserves_exact_units_on_large_sale_and_correction(db, client, cost, price):
    quantity = 100_000
    db.add(Holding(id=1, portfolio_id=1, ticker="TINY", shares=quantity + 1, avg_cost=cost))
    db.commit()
    result = client.put(API + "/holdings/1", json={"shares": 1, "sale_price": price})
    assert result.status_code == 200
    sale = db.query(RealizedTrade).one()

    def check_recap(expected_cost, expected_price):
        detail, total = _csv_rows(portfolio_records.build_realized_recap_csv(
            db, 1, sale.created_at.year
        ))
        unit_price = Decimal(str(expected_price))
        unit_cost = Decimal(str(expected_cost))
        assert Decimal(detail["sale_price_usd"]) == Decimal(str(sale.sale_price)) == unit_price
        assert Decimal(detail["average_cost_usd"]) == Decimal(str(sale.avg_cost)) == unit_cost
        assert Decimal(detail["shares_sold"]) == quantity
        proceeds = quantity * unit_price
        basis = quantity * unit_cost
        assert Decimal(str(sale.realized_gain)) == proceeds - basis
        for row in (detail, total):
            assert Decimal(row["proceeds_usd"]) == proceeds
            assert Decimal(row["average_cost_basis_usd"]) == basis
            assert Decimal(row["realized_gain_usd"]) == proceeds - basis

    check_recap(cost, price)
    result = client.patch(
        f"{API}/trades/{sale.id}", json={"avg_cost": price, "sale_price": cost}
    )
    assert result.status_code == 200
    check_recap(price, cost)


def test_recorded_units_survive_threshold_crossing_and_corrections(db, client, fake_market_data):
    market = fake_market_data()
    db.add(Holding(id=1, portfolio_id=1, ticker="SYN", shares=100_001, avg_cost=0.0099))
    db.commit()
    result = client.put(API + "/holdings/1", json={"shares": 1, "sale_price": 0.0101})
    assert result.status_code == 200
    assert not market.calls
    cases = [
        (0.0101, 0.0099, 20), (0.0102, 0.0099, 30),
        (0.0124, 0.0101, 230), (0.0099, 0.0101, -20), (1.27, 1.25, 2000),
    ]
    for index, (price, cost, gain) in enumerate(cases):
        if index:
            result = client.patch(API + "/trades/1", json={"avg_cost": cost, "sale_price": price})
            assert result.status_code == 200 and result.json()["realized_gain"] == gain
        db.expunge_all()
        sale = db.query(RealizedTrade).one()
        assert (sale.sale_price, sale.avg_cost, sale.realized_gain) == (price, cost, gain)
        pnl = client.get(API + "/pnl").json()["trades"][0]
        assert (pnl["sale_price"], pnl["avg_cost"], pnl["realized_gain"]) == (price, cost, gain)
        summary = client.get(API + "/realized-summary").json()["summary"]
        detail, total = _csv_rows(portfolio_records.build_realized_recap_csv(
            db, 1, sale.created_at.year
        ))
        assert float(detail["sale_price_usd"]) == price
        assert float(detail["average_cost_usd"]) == cost
        for row in (detail, total):
            assert float(row["realized_gain_usd"]) == summary["realized_gain"] == gain
            assert float(row["proceeds_usd"]) == summary["proceeds"] == round(price * 100_000)
            assert float(row["average_cost_basis_usd"]) == summary["cost_basis"] == round(
                cost * 100_000
            )


def test_recap_and_csv_sum_individually_rounded_trades_and_preserve_history(db, client):
    trades = [_sale("SYN", 0.005), _sale("SYN", 0.005)]
    for sale in trades:
        sale.sale_price, sale.realized_gain = 1.005, 1
    db.add_all(trades)
    db.commit()
    recap = client.get(API + "/realized-summary").json()
    rows = _csv_rows(portfolio_records.build_realized_recap_csv(db, 1, recap["year"]))
    for row in (recap["summary"], recap["by_ticker"][0]):
        assert row["proceeds"] == float(rows[-1]["proceeds_usd"]) == 2.02
        assert row["cost_basis"] == float(rows[-1]["average_cost_basis_usd"]) == 0.02
        assert row["realized_gain"] == float(rows[-1]["realized_gain_usd"]) == 2
    assert all(row["proceeds_usd"] == "1.01" for row in rows[:-1])


def test_old_half_cent_gain_is_not_rebuilt_by_a_date_correction_or_export(db, client):
    sale = _sale("LEGACY", 10)
    sale.shares_sold, sale.sale_price, sale.realized_gain = 0.5, 10.01, 0
    db.add(sale)
    db.commit()
    result = client.patch(f"{API}/trades/{sale.id}", json={"sale_date": "2025-01-02"})
    assert result.status_code == 200
    summary = client.get(API + "/realized-summary?year=2025").json()
    assert summary["summary"]["realized_gain"] == 0
    rows = _csv_rows(portfolio_records.build_realized_recap_csv(db, 1, 2025))
    assert [row["realized_gain_usd"] for row in rows] == ["0.00", "0.00"]
    db.expire_all()
    assert sale.realized_gain == 0


def test_unrepresentable_sale_percentage_rolls_back_reduction(db, client):
    holding = Holding(id=1, portfolio_id=1, ticker="TINY", shares=2, avg_cost=1e-320)
    db.add(holding)
    db.commit()
    result = client.put(API + "/holdings/1", json={"shares": 1, "sale_price": 1})
    assert result.status_code == 422
    assert holding.shares == 2 and db.query(RealizedTrade).count() == 0
    assert db.query(PortfolioSnapshot).count() == 0


def test_unrepresentable_sale_percentage_rolls_back_correction(db, client):
    sale = _sale("OLD", 10)
    db.add(sale)
    db.commit()
    result = client.patch(f"{API}/trades/{sale.id}", json={"avg_cost": 1e-320})
    assert result.status_code == 422
    db.expire_all()
    assert sale.avg_cost == 10 and sale.realized_gain == 5
    assert db.query(PortfolioSnapshot).count() == 0


def test_legacy_sale_suppresses_only_affected_results_until_corrected(db, client):
    unknown = _sale("LOSS", 0)
    db.add_all([
        Holding(portfolio_id=1, ticker="LOSS", shares=1, avg_cost=10),
        unknown, _sale("LOSS", 20), _sale("EVEN", 15), _sale("GBP", 0, "GBp"),
    ])
    db.commit()
    value = client.get(API + "/value").json()
    assert value["data_quality"] == "partial" and value["total_value"] == 15
    assert value["total_unrealized_gain"] == 5 and value["total_cost_basis"] == 10
    assert value["total_return"] is None and value["realized_gain"] is None
    assert value["holdings"][0]["total_return_pct"] is None
    assert db.query(PortfolioSnapshot).count() == 0
    pnl = client.get(API + "/pnl").json()
    assert pnl["realized_gain"] is None and pnl["realized_data_quality"] == "partial"
    assert pnl["unknown_cost_trade_count"] == pnl["excluded_realized_trade_count"] == 1
    assert {t["realized_gain"] for t in pnl["trades"]} == {None, -5, 0}
    stats = portfolio_valuation.load_performance(db, 1).realized_by_ticker["LOSS"]
    assert stats["avg_sell_price"] == 15 and stats["shares_sold"] == 2
    assert stats["realized_gain"] is stats["avg_cost"] is stats["cost_basis"] is None
    recap = client.get(API + "/realized-summary").json()
    assert recap["unknown_cost_trade_count"] == 1 and recap["summary"]["proceeds"] == 45
    for key in ("realized_gain", "cost_basis", "return_pct", "winners", "losers"):
        assert recap["summary"][key] is None
    assert recap["best"] is recap["worst"] is None
    url = f"{API}/trades/{unknown.id}"
    assert client.patch(url, json={"sale_price": 12}).status_code == 422
    assert unknown.avg_cost == 0 and unknown.realized_gain == unknown.sale_price == 15
    assert client.patch(url, json={"avg_cost": 10}).status_code == 200
    assert client.get(API + "/pnl").json()["realized_gain"] == 0
    assert unknown.realized_gain == 5


def test_records_keep_known_proceeds_without_inventing_profit(db):
    sale = _sale("UNKNOWN", 0)
    db.add_all([sale, _sale("KNOWN", 10)])
    db.commit()
    rows = _csv_rows(portfolio_records.build_realized_recap_csv(
        db, 1, datetime.now(timezone.utc).year
    ))
    assert rows[0]["average_cost_usd"] == "" and rows[0]["proceeds_usd"] == "15.00"
    for row in (rows[0], rows[-1]):
        assert row["average_cost_basis_usd"] == row["realized_gain_usd"] == ""
        assert row["basis_method"] == "unknown" and "unknown" in row["limitations"]
    assert rows[1]["realized_gain_usd"] == "5.00" and rows[-1]["proceeds_usd"] == "30.00"
    assert rows[1]["sale_price_usd"] == "15.0000" and rows[1]["average_cost_usd"] == "10.0000"
    db.rollback()
    with ZipFile(io.BytesIO(portfolio_records.build_portable_archive(db))) as archive:
        records = _csv_rows(archive.read("realized_trades.csv"))
        assert records[0]["realized_gain"] == "" and records[1]["realized_gain"] == "5.0"
    assert sale.avg_cost == 0 and sale.realized_gain == 15


def test_incomplete_cost_propagates_to_briefing_report_and_bundle(db, monkeypatch):
    db.add_all([
        Holding(portfolio_id=1, ticker="OPEN", shares=2, avg_cost=0),
        Holding(portfolio_id=1, ticker="IDEA", shares=4, avg_cost=0, is_watchlist=True),
        _sale("CLOSED", 0),
    ])
    db.commit()
    monkeypatch.setattr(portfolio_valuation, "get_portfolio_quotes", _quotes)
    monkeypatch.setattr(portfolio_briefing, "get_market_regime", lambda: {})
    snapshot = portfolio_briefing.build_snapshot(db)
    assert snapshot["total_return"]["dollar"] is None
    assert "unknown" in portfolio_briefing.build_fallback(snapshot)["health"]
    report = portfolio_review.build_review_report(db, 1, "month", quote_loader=_quotes)
    assert report["current"]["known_value"] == 30
    assert report["period_activity"]["realized_gain"] is None
    assert report["data_quality"]["missing_cost_tickers"] == ["OPEN"]
    payload = review_bundle.build_review_bundle(db, 1, "month", quote_loader=_quotes)
    with ZipFile(io.BytesIO(payload)) as archive:
        for name in ("review-pack.csv", "data-health.csv", "target-plan.csv"):
            raw = archive.read(name).decode("utf-8-sig")
            assert "missing_cost_tickers,OPEN" in raw and "unknown_cost_trade_count,1" in raw
        html = archive.read("review-pack.html").decode("utf-8")
        assert "Average cost is missing for OPEN" in html
        assert "P&amp;L<b>Unavailable</b>" in html and "$Unavailable" not in html
    comparison = review_comparison.compare_review_bundles(
        payload, payload, same_portfolio_confirmed=True
    )
    assert comparison["ok"] and comparison["known_value"]["status"] == "incomparable"
    assert db.query(PortfolioSnapshot).count() == 0
