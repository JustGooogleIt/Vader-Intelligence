"""Synthetic direct settlement ingestion and recovery regressions."""

import pytest
from _trading_synthetic import T0, TICKER, at, open_ledger
from test_fill_reconciliation_safety import DelayedVenue
from test_trading_executor import make, place, state

from vader_intelligence.trading.gateway import VenueSettlement
from vader_intelligence.trading.ledger import LedgerConflict, LedgerError
from vader_intelligence.trading.portfolio import CashEvent, Settlement, replay


class SettlingVenue(DelayedVenue):
    def __init__(self):
        super().__init__()
        self.venue_settlements = []
        self.listed = []

    def settlements_since(self, cursor):
        return self.listed, cursor

    def _replay(self):
        return replay(
            self.fill_log,
            self.venue_settlements,
            [CashEvent("venue", "deposit", self.cash, T0)],
        )


def settlement(name="settlement", supersedes=None):
    return Settlement(name, TICKER, "yes", "1", "synthetic", at(30), supersedes)


def venue_record(quantity="0"):
    return VenueSettlement(TICKER, "yes", "1", quantity, "0", quantity, "0", at(30), "synthetic")


def test_settlement_and_fill_batch_waits_for_venue_reconciliation(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = SettlingVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        fill = venue.execute(coid, 5, fee="0.05")
        venue.orders[coid]["status"] = "canceled"
        executor.ingest(
            [fill],
            now=at(30),
            settlement=settlement(),
            input_key="settlement-input",
            checkpoint={"seen": True},
        )
        assert ledger.settlements() == []
        assert ledger.processed("settlement-input") is None
        assert state(ledger, coid).filled_quantity == 5
        assert not executor.reconcile(now=at(31)).clean
        assert ledger.settlements() == []
    ledger, executor = make(path, venue)
    with ledger:
        venue.visible = True
        venue.venue_settlements.append(settlement())
        venue.listed = [venue_record("5")]
        assert executor.reconcile(now=at(32)).clean
        assert len(ledger.settlements()) == 1
        assert state(ledger, coid).status == "canceled"
        executor.ingest(
            [fill],
            now=at(33),
            settlement=settlement(),
            input_key="settlement-input",
            checkpoint={"seen": True},
        )
        assert ledger.processed("settlement-input") == {"seen": True}
        assert len(ledger.settlements()) == 1
        assert ledger.verify() == []


def test_open_order_and_late_fill_hold_settlement_pending(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = SettlingVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        executor.ingest(now=at(30), settlement=settlement())
        report = executor.reconcile(now=at(31))
        assert f"settlement_orders_active:{TICKER}" in report.unresolved
        assert ledger.settlements() == []
        assert ledger.projection().portfolio.reserved_cash > 0
        venue.execute(coid, 5, fee="0.05")
        venue.orders[coid]["status"] = "canceled"
        assert not executor.reconcile(now=at(32)).clean
        assert ledger.settlements() == []
        venue.visible = True
        venue.venue_settlements.append(settlement())
        venue.listed = [venue_record("5")]
        assert executor.reconcile(now=at(33)).clean
        assert state(ledger, coid).filled_quantity == 5
        assert len(ledger.settlements()) == 1


def test_zero_position_is_idempotent_but_correction_needs_evidence(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = SettlingVenue()
    venue.listed = [venue_record()]
    venue.venue_settlements.append(settlement())
    ledger, executor = make(path, venue)
    with ledger:
        executor.ingest(now=at(30), settlement=settlement())
        assert executor.reconcile(now=at(31)).clean
        executor.ingest(now=at(32), settlement=settlement())
        assert executor.reconcile(now=at(33)).clean
        correction = settlement("correction", supersedes=ledger.settlements()[0].settlement_id)
        executor.ingest(now=at(34), settlement=correction)
        assert not executor.reconcile(now=at(35)).clean
        assert len(ledger.settlements()) == 1
        assert ledger.verify() == []


class Crash(BaseException):
    pass


@pytest.mark.parametrize("point", ["committed:ingest", "commit:paper_settlement_confirmation"])
def test_settlement_crash_preserves_pending_input(tmp_path, point):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = SettlingVenue()
    venue.listed = [venue_record()]
    venue.venue_settlements.append(settlement())
    ledger, executor = make(path, venue)
    with ledger:

        def fault(label):
            if label == point:
                raise Crash()

        if point == "committed:ingest":
            ledger.fault = fault
            with pytest.raises(Crash):
                executor.ingest(now=at(30), settlement=settlement(), input_key="input")
        else:
            executor.ingest(now=at(30), settlement=settlement(), input_key="input")
            ledger.fault = fault
            with pytest.raises(Crash):
                executor.reconcile(now=at(31))
        ledger.fault = None
        assert executor.needs_reconcile
        assert len(ledger.settlements()) == (0 if point == "committed:ingest" else 1)
        assert ledger.processed("input") is None
    ledger, executor = make(path, venue)
    with ledger:
        assert executor.reconcile(now=at(32)).clean
        assert len(ledger.settlements()) == 1
        executor.ingest(
            now=at(30), settlement=settlement(), input_key="input", checkpoint={"ok": True}
        )
        assert ledger.processed("input") == {"ok": True}


def test_conflicting_pending_settlement_is_rejected(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = SettlingVenue()
    venue.listed = [venue_record()]
    venue.venue_settlements.append(settlement())
    ledger, executor = make(path, venue)
    with ledger:
        executor.ingest(now=at(30), settlement=settlement())
        altered = Settlement("settlement", TICKER, "no", "0", "synthetic", at(30))
        with pytest.raises(LedgerConflict):
            executor.ingest(now=at(31), settlement=altered)
        assert ledger.settlements() == []
        assert executor.reconcile(now=at(32)).clean
        assert ledger.settlements()[0].result == settlement().result


def test_late_fill_on_previously_settled_market_is_unrecoverable(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = SettlingVenue()
    ledger, executor = make(path, venue)
    with ledger:
        coid = place(executor).order.client_order_id
        late = venue.execute(coid, 2, fee="0.02")
        venue.orders[coid]["filled"] = 0  # all venue views lag the synthetic fill
        venue.orders[coid]["status"] = "canceled"
        assert executor.reconcile(now=at(20)).clean
        venue.listed = [venue_record()]
        executor.ingest(now=at(30), settlement=settlement())
        assert executor.reconcile(now=at(31)).clean
        with pytest.raises(LedgerConflict, match="settled market"):
            executor.ingest([late], now=at(32))
        assert len(ledger.settlements()) == 1


def test_live_direct_settlement_is_refused_without_mutation(tmp_path):
    path = tmp_path / "live.sqlite3"
    open_ledger(path, "live").close()
    venue = DelayedVenue()
    venue.environment = "live"
    venue.source = "exchange"
    ledger, executor = make(path, venue, "live")
    with ledger:
        ledger.set_kill_switch(False, "synthetic test", "test", at(29))
        with pytest.raises(LedgerError, match="direct.*settlement"):
            executor.ingest(now=at(30), settlement=settlement(), input_key="not-processed")
        assert ledger.kill_switch().engaged
        assert ledger.settlements() == []
        assert ledger.processed("not-processed") is None
    ledger, executor = make(path, venue, "live")
    with ledger:
        assert ledger.kill_switch().engaged
        assert ledger.settlements() == []
