"""Synthetic tests for overlapping caller and independent venue settlements."""

from dataclasses import replace

import pytest
from _trading_synthetic import TICKER, at, open_ledger
from test_settlement_ingest_safety import settlement
from test_settlement_state_safety import IndependentVenue, with_holding
from test_trading_executor import make

from vader_intelligence.trading.gateway import VenueSettlement
from vader_intelligence.trading.portfolio import Settlement


class ListingVenue(IndependentVenue):
    def __init__(self):
        super().__init__()
        self.listed = []

    def settlements_since(self, cursor):
        return self.listed, cursor


class CursorListingVenue(ListingVenue):
    def __init__(self):
        super().__init__()
        self.reads = []

    def settlements_since(self, cursor):
        self.reads.append(cursor)
        return (self.listed if cursor is None else []), "seen"


def record(quantity="5", **changes):
    item = VenueSettlement(TICKER, "yes", "1", quantity, "0", quantity, "0", at(30), "synthetic")
    return replace(item, **changes)


def scenario(tmp_path, *, listing_first=False, venue_type=ListingVenue):
    path, _, ledger, executor = with_holding(tmp_path)
    venue = venue_type()
    venue.orders = executor.gateway.orders
    venue.fill_log = executor.gateway.fill_log
    venue.venue_settlements.append(settlement())
    venue.listed = [record()]
    executor.gateway = venue
    if listing_first:
        assert executor.reconcile(now=at(30)).clean
        assert len(ledger.settlements()) == 1
    executor.ingest(now=at(30), settlement=settlement(), input_key="input", checkpoint={"ok": True})
    return path, venue, ledger, executor


@pytest.mark.parametrize("listing_first", [False, True])
def test_equivalent_listing_and_caller_settlement(tmp_path, listing_first):
    path, venue, ledger, executor = scenario(tmp_path, listing_first=listing_first)
    with ledger:
        assert executor.reconcile(now=at(31)).clean
        executor.ingest(
            now=at(30), settlement=settlement(), input_key="input", checkpoint={"ok": True}
        )
        assert ledger.processed("input") == {"ok": True}
        assert len(ledger.settlements()) == 1
        assert ledger.verify() == []
    ledger, executor = make(path, venue)
    with ledger:
        assert executor.reconcile(now=at(32)).clean
        executor.ingest(now=at(30), settlement=settlement())
        assert len(ledger.settlements()) == 1


def test_zero_position_requires_matching_venue_evidence(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = ListingVenue()
    venue.listed = [record("0")]
    venue.venue_settlements.append(settlement())
    ledger, executor = make(path, venue)
    with ledger:
        executor.ingest(
            now=at(30), settlement=settlement(), input_key="zero", checkpoint={"ok": True}
        )
        assert executor.reconcile(now=at(31)).clean
        executor.ingest(
            now=at(30), settlement=settlement(), input_key="zero", checkpoint={"ok": True}
        )
        assert ledger.processed("zero") == {"ok": True}
        assert len(ledger.settlements()) == 1


def test_advanced_settlement_cursor_replays_evidence(tmp_path):
    _, venue, ledger, executor = scenario(
        tmp_path, listing_first=True, venue_type=CursorListingVenue
    )
    with ledger:
        assert executor.reconcile(now=at(31)).clean
        assert venue.reads[-2:] == [None, "seen"]
        assert len(ledger.settlements()) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"result": "no", "settlement_value": "0", "revenue": "0"},
        {"revenue": "4"},
        {"yes_count": "4"},
        {"no_count": "1"},
        {"fee": "0.01"},
        {"settled_at": at(29)},
        {"source_ref": "other"},
    ],
)
def test_differing_listing_is_never_conflated(tmp_path, change):
    _, venue, ledger, executor = scenario(tmp_path)
    with ledger:
        venue.listed = [record(**change)]
        assert not executor.reconcile(now=at(31)).clean
        assert ledger.processed("input") is None
        assert ledger.settlements() == []


def test_different_venue_ticker_cannot_confirm_pending_settlement(tmp_path):
    _, venue, ledger, executor = scenario(tmp_path)
    with ledger:
        venue.listed = [record(ticker=TICKER + "-OTHER")]
        assert not executor.reconcile(now=at(31)).clean
        assert ledger.processed("input") is None
        assert ledger.settlements() == []


def test_new_caller_identity_is_not_implicitly_aliased(tmp_path):
    _, _, ledger, executor = scenario(tmp_path)
    with ledger:
        assert executor.reconcile(now=at(31)).clean
        original = ledger.settlements()[0]
        other = Settlement("different-id", TICKER, "yes", "1", "synthetic", at(30))
        executor.ingest(now=at(32), settlement=other)
        assert not executor.reconcile(now=at(33)).clean
        assert ledger.settlements() == [original]


def test_revised_venue_record_after_alias_remains_unresolved(tmp_path):
    _, venue, ledger, executor = scenario(tmp_path)
    with ledger:
        assert executor.reconcile(now=at(31)).clean
        original = ledger.settlements()[0]
        venue.listed = [record(revenue="4")]
        report = executor.reconcile(now=at(32))
        assert f"settlement_conflict:{TICKER}" in report.unresolved
        assert ledger.settlements() == [original]


class Crash(BaseException):
    pass


def test_overlap_commit_crash_retries_from_durable_evidence(tmp_path):
    path, venue, ledger, executor = scenario(tmp_path)
    with ledger:

        def fault(label):
            if label == "committed:paper_venue_overlap":
                raise Crash()

        ledger.fault = fault
        with pytest.raises(Crash):
            executor.reconcile(now=at(31))
        ledger.fault = None
        assert len(ledger.settlements()) == 1
        assert ledger.processed("input") is None
    ledger, executor = make(path, venue)
    with ledger:
        assert executor.reconcile(now=at(32)).clean
        executor.ingest(
            now=at(30), settlement=settlement(), input_key="input", checkpoint={"ok": True}
        )
        assert ledger.processed("input") == {"ok": True}
        assert len(ledger.settlements()) == 1


def test_correction_is_not_conflated_with_venue_settlement(tmp_path):
    _, _, ledger, executor = scenario(tmp_path)
    with ledger:
        assert executor.reconcile(now=at(31)).clean
        canonical = ledger.settlements()[0]
        correction = Settlement(
            "other", TICKER, "yes", "1", "synthetic", at(30), canonical.settlement_id
        )
        executor.ingest(now=at(32), settlement=correction)
        assert not executor.reconcile(now=at(33)).clean
        assert ledger.settlements() == [canonical]
