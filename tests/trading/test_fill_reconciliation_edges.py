"""Additional synthetic checks for fill pagination and recovery."""

import pytest
from _trading_synthetic import D, at, open_ledger
from test_fill_reconciliation_safety import DelayedVenue
from test_trading_executor import make, place, state

from vader_intelligence.trading.gateway import GatewayEvent


class Interrupted(BaseException):
    pass


def test_cancel_and_gateway_event_cannot_release_a_missing_fill(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        venue.execute(coid, 3, fee="0.03")
        assert f"fills_missing:{coid}" in executor.reconcile(now=at(20)).unresolved
        executor.ingest([GatewayEvent("terminal", coid, "canceled")], now=at(21))
        assert executor.cancel(coid, now=at(22)).status == "pending"
        assert ledger.projection().portfolio.reserved_cash > 0
        venue.visible = True
        assert executor.reconcile(now=at(23)).clean
        assert state(ledger, coid).status == "canceled"


def test_crash_after_obligation_keeps_reservation(tmp_path, monkeypatch):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        venue.execute(coid, 4, fee="0.04")
        venue.orders[coid]["status"] = "canceled"

        def crash(*, replay):
            raise Interrupted()

        monkeypatch.setattr(executor, "_reconcile_fills", crash)
        with pytest.raises(Interrupted):
            executor.reconcile(now=at(20))
        assert executor.needs_reconcile
        assert ledger.projection().portfolio.reserved_cash > 0
    ledger, executor = make(path, venue)
    with ledger:
        venue.lookup_error = True
        assert f"fills_missing:{coid}" in executor.reconcile(now=at(21)).unresolved
        assert ledger.projection().portfolio.reserved_cash > 0


def test_partial_fill_persists_across_pages_and_duplicate_replay(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        first = venue.execute(coid, 2, fee="0.02")
        second = venue.execute(coid, 3, fee="0.03")
        venue.orders[coid]["status"] = "canceled"
        pages = {None: ([], "a"), "a": ([first], "b"), "b": ([first, second], "c"), "c": ([], "c")}
        venue.fills_since = lambda cursor: pages[cursor]
        venue.visible = True
        assert executor.reconcile(now=at(20)).clean
        assert state(ledger, coid).filled_quantity == D(5)
        assert ledger.projection().portfolio.reserved_cash == 0
        assert executor.reconcile(now=at(21)).clean
        assert ledger.verify() == []


def test_lower_later_venue_count_does_not_erase_obligation(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        venue.execute(coid, 5, fee="0.05")
        venue.orders[coid]["status"] = "canceled"
        assert f"fills_missing:{coid}" in executor.reconcile(now=at(20)).unresolved
        venue.orders[coid]["filled"] = D(2)
        assert f"fills_missing:{coid}" in executor.reconcile(now=at(21)).unresolved
        assert ledger.projection().portfolio.reserved_cash > 0


def test_cursor_cycle_fails_closed(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        venue.execute(coid, 5, fee="0.05")
        venue.orders[coid]["status"] = "canceled"
        pages = {None: ([], "a"), "a": ([], "b"), "b": ([], "a")}
        venue.fills_since = lambda cursor: pages[cursor]
        report = executor.reconcile(now=at(20))
        assert "fills_cursor_cycle" in report.unresolved
        assert f"fills_missing:{coid}" in report.unresolved
        assert ledger.projection().portfolio.reserved_cash > 0
