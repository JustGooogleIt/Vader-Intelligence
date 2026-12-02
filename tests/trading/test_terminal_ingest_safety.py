"""Synthetic regressions for unconfirmed terminal stream events."""

import pytest
from _trading_synthetic import at, make_intent, open_ledger
from test_fill_reconciliation_safety import DelayedVenue
from test_trading_executor import make, place, state

from vader_intelligence.trading.gateway import GatewayEvent, OrderStatus
from vader_intelligence.trading.ledger import LedgerConflict
from vader_intelligence.trading.orders import OrderEvent
from vader_intelligence.trading.risk import Rejection


def test_terminal_event_count_cannot_release_before_fill_lookup(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        venue.execute(coid, 5, fee="0.05")
        venue.orders[coid]["status"] = "canceled"
        event = GatewayEvent("terminal-count", coid, "canceled", payload={"filled_quantity": "5"})
        executor.ingest([event], now=at(20))
        assert state(ledger, coid).active
        assert ledger.projection().portfolio.reserved_cash > 0
        blocked = place(executor, make_intent(t=21, rationale="blocked"), t=21)
        assert isinstance(blocked.decision, Rejection)
        assert "state_unknown" in blocked.decision.reasons
    ledger, executor = make(path, venue)
    with ledger:
        assert not executor.reconcile(now=at(22)).clean
        assert state(ledger, coid).active
        venue.visible = True
        assert executor.reconcile(now=at(23)).clean
        assert state(ledger, coid).status == "canceled"
        executor.ingest([event], now=at(24))
        assert ledger.verify() == []


@pytest.mark.parametrize("payload", [{}, {"filled_quantity": "0"}])
def test_terminal_event_needs_confirmation_even_without_fills(tmp_path, payload):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        event = GatewayEvent("zero-or-unknown", coid, "expired", payload=payload)
        executor.ingest([event], now=at(20))
        executor.ingest([event], now=at(21))
        assert state(ledger, coid).active
        assert not executor.reconcile(now=at(22)).clean
    ledger, executor = make(path, venue)
    with ledger:
        venue.lookup_error = True
        assert not executor.reconcile(now=at(23)).clean
        assert state(ledger, coid).active
        venue.lookup_error = False
        venue.orders[coid]["status"] = "expired"
        assert executor.reconcile(now=at(24)).clean
        assert state(ledger, coid).status == "expired"


@pytest.mark.parametrize("reported", ["-1", "not-a-number", "NaN", None, True])
def test_invalid_count_stays_unconfirmed_after_restart(tmp_path, reported):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        executor.ingest(
            [GatewayEvent("bad-count", coid, "canceled", payload={"filled_quantity": reported})],
            now=at(20),
        )
        venue.orders[coid]["status"] = "canceled"
        assert "terminal_unconfirmed:bad-count" in executor.reconcile(now=at(21)).unresolved
        assert state(ledger, coid).active
    ledger, executor = make(path, venue)
    with ledger:
        assert "terminal_unconfirmed:bad-count" in executor.reconcile(now=at(22)).unresolved
        assert state(ledger, coid).active


def test_lookup_for_another_order_does_not_confirm(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        executor.ingest([GatewayEvent("wrong-order", coid, "canceled")], now=at(20))
        venue.lookup = lambda _: OrderStatus("different-order", "canceled", 0)
        report = executor.reconcile(now=at(21))
        assert f"lookup_mismatch:{coid}" in report.unresolved
        assert "terminal_unconfirmed:wrong-order" in report.unresolved
        assert state(ledger, coid).active


def test_stream_count_above_lagging_lookup_is_not_ignored(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        venue.orders[coid]["status"] = "canceled"
        executor.ingest(
            [GatewayEvent("ahead", coid, "canceled", payload={"filled_quantity": "5"})],
            now=at(20),
        )
        report = executor.reconcile(now=at(21))
        assert "terminal_unconfirmed:ahead" in report.unresolved
        assert f"fills_missing:{coid}" in report.unresolved
        assert state(ledger, coid).active


class Crash(BaseException):
    pass


@pytest.mark.parametrize("point", ["committed:ingest", "commit:terminal_confirmation"])
def test_terminal_crash_boundaries_remain_fail_closed(tmp_path, point):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        event = GatewayEvent("crash-terminal", coid, "canceled")
        venue.orders[coid]["status"] = "canceled"

        def fault(label):
            if label == point:
                raise Crash()

        if point == "committed:ingest":
            ledger.fault = fault
            with pytest.raises(Crash):
                executor.ingest([event], now=at(20))
        else:
            executor.ingest([event], now=at(20))
            ledger.fault = fault
            with pytest.raises(Crash):
                executor.reconcile(now=at(21))
        ledger.fault = None
        assert executor.needs_reconcile
        assert state(ledger, coid).active
    ledger, executor = make(path, venue)
    with ledger:
        venue.lookup_error = True
        assert not executor.reconcile(now=at(22)).clean
        assert state(ledger, coid).active
        venue.lookup_error = False
        assert executor.reconcile(now=at(23)).clean
        assert state(ledger, coid).status == "canceled"


def test_legacy_terminal_redelivery_requires_new_confirmation(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        event = GatewayEvent("legacy-terminal", coid, "canceled", payload={"filled_quantity": "5"})
        ledger.append_event(
            OrderEvent(
                "legacy-terminal",
                coid,
                "canceled",
                "simulated",
                at(15),
                payload={"filled_quantity": "5"},
            )
        )
        assert not state(ledger, coid).active
        executor.ingest([event], now=at(20))
        venue.orders[coid]["status"] = "canceled"
        report = executor.reconcile(now=at(21))
        assert "terminal_unconfirmed:legacy-terminal" in report.unresolved
        assert f"fills_missing:{coid}" in report.unresolved
        blocked = place(executor, make_intent(t=22, rationale="legacy"), t=22)
        assert isinstance(blocked.decision, Rejection)


def test_conflicting_duplicate_terminal_event_is_rejected(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    ledger, executor = make(path, DelayedVenue())
    with ledger:
        coid = place(executor).order.client_order_id
        executor.ingest([GatewayEvent("duplicate", coid, "canceled")], now=at(20))
        with pytest.raises(LedgerConflict):
            executor.ingest([GatewayEvent("duplicate", coid, "expired")], now=at(21))
        assert state(ledger, coid).active
