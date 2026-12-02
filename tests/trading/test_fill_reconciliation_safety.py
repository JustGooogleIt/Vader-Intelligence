"""Synthetic venue regressions for durable missing-fill obligations."""

from dataclasses import replace

from _trading_synthetic import D, FakeVenue, at, make_intent, open_ledger
from test_trading_executor import make, place, state

from vader_intelligence.trading.executor import FILLS_CURSOR
from vader_intelligence.trading.orders import OrderEvent
from vader_intelligence.trading.risk import Approval, Rejection


class DelayedVenue(FakeVenue):
    def __init__(self):
        super().__init__()
        self.visible = False
        self.read_cursors = []

    def fills_since(self, cursor):
        self.read_cursors.append(cursor)
        if not self.visible:
            return [], cursor
        return super().fills_since(cursor)

    def positions(self):
        return super().positions() if self.visible else {}

    def balance(self):
        return super().balance() if self.visible else self.cash


def test_terminal_gap_survives_repeated_passes_and_restart(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        first = place(executor)
        assert isinstance(first.decision, Approval)
        coid = first.order.client_order_id
        venue.execute(coid, 5, fee="0.09")
        venue.orders[coid]["status"] = "canceled"
        for t in (20, 21):
            assert f"fills_missing:{coid}" in executor.reconcile(now=at(t)).unresolved
            assert ledger.projection().portfolio.reserved_cash > 0
        blocked = place(executor, make_intent(t=22, rationale="blocked"), t=22)
        assert isinstance(blocked.decision, Rejection)
        assert "state_unknown" in blocked.decision.reasons
    ledger, executor = make(path, venue)
    with ledger:
        assert f"fills_missing:{coid}" in executor.reconcile(now=at(23)).unresolved
        assert ledger.projection().portfolio.reserved_cash > 0
        venue.visible = True
        assert executor.reconcile(now=at(24)).clean
        assert state(ledger, coid).filled_quantity == D(5)
        assert state(ledger, coid).status == "canceled"
        assert ledger.projection().portfolio.reserved_cash == 0
        assert executor.reconcile(now=at(25)).clean
        assert ledger.verify() == []


def test_existing_terminal_observation_and_advanced_cursor_recover(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        venue.execute(coid, 5, fee="0.09")
        venue.orders[coid]["status"] = "canceled"
        ledger.append_event(
            OrderEvent(
                "old-terminal",
                coid,
                "reconciled",
                "simulated",
                at(11),
                payload={"status": "canceled", "filled_quantity": "5"},
            )
        )
        ledger.set_checkpoint(FILLS_CURSOR, {"cursor": "1"}, at(12))
        assert f"fills_missing:{coid}" in executor.reconcile(now=at(20)).unresolved
        assert venue.read_cursors[-1] is None
        venue.visible = True
        assert executor.reconcile(now=at(21)).clean
        assert state(ledger, coid).filled_quantity == D(5)


def test_changed_duplicate_fill_never_clears_gap(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        first_fill = venue.execute(coid, 2, fee="0.02")
        venue.orders[coid]["filled"] = D(5)
        venue.orders[coid]["status"] = "canceled"
        ledger.append_fill(first_fill)
        venue.fill_log[0] = replace(first_fill, quantity=D(3))
        venue.visible = True
        report = executor.reconcile(now=at(20))
        assert f"fill_conflict:{first_fill.fill_id}" in report.unresolved
        assert f"fills_missing:{coid}" in report.unresolved
        assert ledger.projection().portfolio.reserved_cash > 0
