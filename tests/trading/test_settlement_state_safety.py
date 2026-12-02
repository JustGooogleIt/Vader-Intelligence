"""Synthetic independent-venue post-settlement verification regressions."""

import pytest
from _trading_synthetic import T0, D, at, open_ledger
from test_fill_reconciliation_safety import DelayedVenue
from test_settlement_ingest_safety import settlement
from test_trading_executor import make, place

from vader_intelligence.trading.gateway import VenueSettlement
from vader_intelligence.trading.ledger import LedgerError
from vader_intelligence.trading.portfolio import CashEvent, replay


class IndependentVenue(DelayedVenue):
    def __init__(self):
        super().__init__()
        self.visible = True
        self.venue_settlements = []

    def _replay(self):
        return replay(
            self.fill_log,
            self.venue_settlements,
            [CashEvent("venue", "deposit", self.cash, T0)],
        )

    def settlements_since(self, cursor):
        before = replay(self.fill_log, (), [CashEvent("venue", "deposit", self.cash, T0)])
        records = []
        for s in self.venue_settlements:
            held = before.holding(s.ticker)
            revenue = held.yes_qty * s.settlement_value + held.no_qty * (D(1) - s.settlement_value)
            records.append(
                VenueSettlement(
                    s.ticker,
                    s.result,
                    s.settlement_value,
                    held.yes_qty,
                    held.no_qty,
                    revenue,
                    D(0),
                    s.effective_at,
                    s.source_ref,
                )
            )
        return records, cursor


def with_holding(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = IndependentVenue()
    ledger, executor = make(path, venue)
    coid = place(executor).order.client_order_id
    venue.execute(coid, 5, fee="0.05")
    venue.orders[coid]["status"] = "canceled"
    assert executor.reconcile(now=at(20)).clean
    return path, venue, ledger, executor


def test_pre_settlement_venue_does_not_give_false_clean(tmp_path):
    path, venue, ledger, executor = with_holding(tmp_path)
    with ledger:
        executor.ingest(
            now=at(30), settlement=settlement(), input_key="input", checkpoint={"ok": True}
        )
        report = executor.reconcile(now=at(31))
        assert not report.clean
        assert ledger.settlements() == []
        assert ledger.processed("input") is None
    ledger, executor = make(path, venue)
    with ledger:
        assert not executor.reconcile(now=at(32)).clean
        venue.venue_settlements.append(settlement())
        assert executor.reconcile(now=at(33)).clean
        executor.ingest(
            now=at(30), settlement=settlement(), input_key="input", checkpoint={"ok": True}
        )
        assert ledger.processed("input") == {"ok": True}
        assert len(ledger.settlements()) == 1


def test_already_settled_venue_matches_prospective_portfolio(tmp_path):
    path, venue, ledger, executor = with_holding(tmp_path)
    with ledger:
        venue.venue_settlements.append(settlement())
        executor.ingest(now=at(30), settlement=settlement())
        assert executor.reconcile(now=at(31)).clean
        assert len(ledger.settlements()) == 1
        assert ledger.verify() == []


def test_post_commit_mismatch_remains_pending_across_restart(tmp_path):
    path, venue, ledger, executor = with_holding(tmp_path)
    with ledger:
        venue.venue_settlements.append(settlement())
        executor.ingest(
            now=at(30), settlement=settlement(), input_key="input", checkpoint={"ok": True}
        )
        original_balance = venue.balance
        calls = []

        def changing_balance():
            calls.append(True)
            return original_balance() + (1 if len(calls) >= 3 else 0)

        venue.balance = changing_balance
        report = executor.reconcile(now=at(31))
        assert "settlement_post_state_unconfirmed" in report.unresolved
        assert len(ledger.settlements()) == 1
        assert ledger.processed("input") is None
        executor.ingest(
            now=at(30), settlement=settlement(), input_key="input", checkpoint={"ok": True}
        )
        assert ledger.processed("input") is None
    venue.balance = original_balance
    ledger, executor = make(path, venue)
    with ledger:
        assert executor.reconcile(now=at(32)).clean
        executor.ingest(
            now=at(30), settlement=settlement(), input_key="input", checkpoint={"ok": True}
        )
        assert ledger.processed("input") == {"ok": True}


class Crash(BaseException):
    pass


def test_crash_after_settlement_commit_keeps_verification_pending(tmp_path):
    path, venue, ledger, executor = with_holding(tmp_path)
    with ledger:
        venue.venue_settlements.append(settlement())
        executor.ingest(now=at(30), settlement=settlement(), input_key="input")

        def fault(label):
            if label == "committed:paper_settlement_confirmation":
                raise Crash()

        ledger.fault = fault
        with pytest.raises(Crash):
            executor.reconcile(now=at(31))
        ledger.fault = None
        assert len(ledger.settlements()) == 1
        assert ledger.processed("input") is None
        assert executor.needs_reconcile
    ledger, executor = make(path, venue)
    with ledger:
        venue.venue_settlements.clear()
        assert not executor.reconcile(now=at(32)).clean
        assert ledger.processed("input") is None
        venue.venue_settlements.append(settlement())
        assert executor.reconcile(now=at(33)).clean


def test_live_nested_settlement_refusal_does_not_claim_kill_switch(tmp_path):
    path = tmp_path / "live.sqlite3"
    open_ledger(path, "live").close()
    venue = DelayedVenue()
    venue.environment = "live"
    venue.source = "exchange"
    ledger, executor = make(path, venue, "live")
    with ledger:
        ledger.set_kill_switch(False, "synthetic", "test", at(10))
        with pytest.raises(LedgerError, match="inside a ledger transaction"):
            with ledger.transaction("caller"):
                executor.ingest(now=at(30), settlement=settlement())
        assert not ledger.kill_switch().engaged
        assert ledger.settlements() == []
