"""Competing portfolio requests share one SQLite writer and fresh financial facts."""

from concurrent.futures import ThreadPoolExecutor
import threading

from fastapi import HTTPException
import pytest
from sqlalchemy import event

from app.models import Holding, Portfolio, PortfolioSnapshot, RealizedTrade
from app.routers import portfolio as portfolio_router
from app.schemas import HoldingRemoval, HoldingUpdate
from app.services import portfolio_planning, portfolio_valuation


@pytest.mark.parametrize(
    "action,value,gain",
    [("keep", 200, 100), ("sell", 100, 100), ("remove", 0, 100), ("research", 0, 0)],
)
def test_snapshot_uses_fresh_ownership_after_quote_discovery(session_factory, action, value, gain):
    with session_factory() as db:
        db.add(Holding(id=1, portfolio_id=1, ticker="RACE", shares=10, avg_cost=10))
        db.commit()

        def quotes(tickers):
            assert tickers == ["RACE"] and not db.in_transaction()
            with session_factory() as writer:
                if action == "sell":
                    reduction = HoldingUpdate(shares=5, sale_price=20)
                    portfolio_router.update_holding(1, reduction, writer)
                elif action == "remove":
                    sale = HoldingRemoval(
                        sale_price=20, sale_currency="USD", sale_price_source="manual_entry"
                    )
                    portfolio_router.remove_holding(1, writer, data=sale)
                elif action == "research":
                    portfolio_router.update_holding(1, HoldingUpdate(is_watchlist=True), writer)
            return [{"ticker": "RACE", "current_price": 20, "currency": "USD"}]

        result = portfolio_valuation.evaluate(db, 1, quote_loader=quotes, record_snapshot=True)
        assert result.snapshot_recorded
        assert (result.total_value, result.total_return) == (value, gain)
        saved = db.query(PortfolioSnapshot).one()
        assert (saved.total_value, saved.total_return) == (value, gain)


def test_snapshot_refuses_a_deleted_portfolio(session_factory):
    with session_factory() as db:
        def quotes(_tickers):
            with session_factory() as writer:
                writer.delete(writer.get(Portfolio, 1))
                writer.commit()
            return []

        with pytest.raises(portfolio_valuation.PortfolioChanged):
            portfolio_valuation.evaluate(db, 1, quote_loader=quotes, record_snapshot=True)
        assert not db.in_transaction()
        assert db.query(PortfolioSnapshot).count() == 0


def test_target_replacements_serialize_before_loading_assignments(session_factory):
    first_locked = threading.Event()
    second_attempt = threading.Event()
    with session_factory() as first, session_factory() as second:
        first.add_all([
            Holding(id=i, portfolio_id=1, ticker=ticker, shares=1, avg_cost=1)
            for i, ticker in enumerate(("AAA", "BBB"), 1)
        ])
        first.commit()
        stale = second.query(Holding).order_by(Holding.id).all()

        @event.listens_for(first, "before_flush", once=True)
        def pause_first(*_args):
            first_locked.set()
            assert second_attempt.wait(5)

        @event.listens_for(second.connection(), "before_cursor_execute")
        def second_writer(_conn, _cursor, statement, *_args):
            if statement == "BEGIN IMMEDIATE":
                second_attempt.set()

        replace = portfolio_planning.replace_targets
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(replace, first, 1, [(1, 10000), (2, None)])
            assert first_locked.wait(5)
            b = pool.submit(replace, second, 1, [(1, None), (2, 10000)])
            for result, expected in [(a, [10000, None]), (b, [None, 10000])]:
                snapshot = result.result(timeout=10)
                assert snapshot["target_total_bps"] == 10000
                assert [item["target_weight_bps"] for item in snapshot["items"]] == expected

        assert [item.target_weight_bps for item in stale] == [None, 10000]
        first.get(Holding, 1).is_watchlist = True
        first.commit()
        with pytest.raises(ValueError, match="eligible"):
            replace(second, 1, [(1, 10000), (2, None)])
        assert not second.in_transaction()
        assert portfolio_planning.target_snapshot(first, 1)["target_total_bps"] == 10000


@pytest.mark.parametrize("research", [True, False])
@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_stale_ownership_blocks_edit_and_removal_with_unchanged_share_count(
    session_factory, research, method
):
    with session_factory() as editor, session_factory() as writer:
        editor.add(Holding(
            id=1, portfolio_id=1, ticker="LOOK", shares=4, avg_cost=10, is_watchlist=research
        ))
        editor.commit()
        row = editor.get(Holding, 1)
        expected = {
            "expected_shares": row.shares, "expected_avg_cost": row.avg_cost,
            "expected_is_watchlist": row.is_watchlist,
        }
        portfolio_router.update_holding(1, HoldingUpdate(is_watchlist=not research), writer)
        with pytest.raises(HTTPException) as error:
            if method == "PUT":
                data = HoldingUpdate(notes="stale", **expected)
                portfolio_router.update_holding(1, data, editor)
            else:
                removal = HoldingRemoval(
                    sale_price=15, sale_currency="USD", sale_price_source="manual_entry", **expected
                )
                portfolio_router.remove_holding(1, editor, data=removal)
        assert error.value.status_code == 409 and error.value.detail["code"] == "holding_changed"
        assert row.is_active and row.is_watchlist != research and row.notes is None
        assert editor.query(RealizedTrade).count() == 0
        if row.is_watchlist:
            archive = HoldingUpdate(is_active=False, expected_is_watchlist=True)
            portfolio_router.update_holding(1, archive, editor)
            assert not row.is_active
