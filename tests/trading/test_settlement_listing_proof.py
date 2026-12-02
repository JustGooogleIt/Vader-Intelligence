"""Synthetic regressions for fresh independent settlement listing evidence."""

import pytest
from _trading_synthetic import TICKER, at, make_intent, open_ledger
from test_fill_reconciliation_safety import DelayedVenue
from test_settlement_identity_safety import CursorListingVenue, ListingVenue, record, scenario
from test_settlement_ingest_safety import settlement
from test_trading_executor import make, place

from vader_intelligence.trading import executor as executor_module
from vader_intelligence.trading.gateway import UnreadableSettlement
from vader_intelligence.trading.portfolio import Settlement


def test_missing_listing_cannot_confirm_settlement_or_checkpoint(tmp_path):
    path, venue, ledger, executor = scenario(tmp_path)
    with ledger:
        venue.listed = []
        assert not executor.reconcile(now=at(31)).clean
        assert ledger.settlements() == []
        assert ledger.processed("input") is None
    ledger, executor = make(path, venue)
    with ledger:
        assert not executor.reconcile(now=at(32)).clean
        venue.listed = [record()]
        assert executor.reconcile(now=at(33)).clean


def test_independent_gateway_without_listing_cannot_confirm(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = DelayedVenue()
    ledger, executor = make(path, venue)
    with ledger:
        executor.ingest(now=at(30), settlement=settlement(), input_key="missing")
        assert "settlement_listing_unavailable" in executor.reconcile(now=at(31)).unresolved
        assert ledger.processed("missing") is None
    ledger, executor = make(path, venue)
    with ledger:
        assert "settlement_listing_unavailable" in executor.reconcile(now=at(32)).unresolved
        assert ledger.settlements() == []


def test_zero_holding_hidden_opposite_result_stays_pending(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = ListingVenue()
    venue.venue_settlements = [Settlement("venue-no", TICKER, "no", "0", "synthetic", at(30))]
    venue.listed = []
    ledger, executor = make(path, venue)
    with ledger:
        executor.ingest(
            now=at(30), settlement=settlement(), input_key="zero", checkpoint={"ok": True}
        )
        assert not executor.reconcile(now=at(31)).clean
        assert ledger.settlements() == []
        assert ledger.processed("zero") is None
        venue.listed = [record("0", result="no", settlement_value="0")]
        assert not executor.reconcile(now=at(32)).clean
        assert ledger.settlements() == []


def test_applied_settlement_stays_pending_without_fresh_proof(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    open_ledger(path).close()
    venue = ListingVenue()
    venue.venue_settlements = [settlement()]
    ledger, executor = make(path, venue)
    with ledger:
        ledger.append_settlement(settlement())  # legacy history cannot be rewritten
        executor.ingest(now=at(30), settlement=settlement(), input_key="legacy")
        assert not executor.reconcile(now=at(31)).clean
        assert ledger.processed("legacy") is None
        venue.listed = [record("0")]
        assert executor.reconcile(now=at(32)).clean
        assert len(ledger.settlements()) == 1


def test_revision_hidden_by_incremental_cursor_is_detected(tmp_path):
    _, venue, ledger, executor = scenario(tmp_path, venue_type=CursorListingVenue)
    with ledger:
        assert executor.reconcile(now=at(31)).clean
        venue.listed = [record(revenue="4")]
        report = executor.reconcile(now=at(32))
        assert f"settlement_conflict:{TICKER}" in report.unresolved
        assert venue.reads[-1] is None or None in venue.reads[-2:]


def test_new_buy_rechecks_hidden_revision_without_explicit_reconcile(tmp_path):
    _, venue, ledger, executor = scenario(tmp_path, venue_type=CursorListingVenue)
    with ledger:
        assert executor.reconcile(now=at(31)).clean
        venue.listed = [record(revenue="4")]
        submitted_before = len(venue.submit_calls)
        result = place(executor, make_intent(t=32, rationale="fresh proof"), t=32)
        assert "state_unknown" in result.decision.reasons
        assert len(venue.submit_calls) == submitted_before
        assert f"settlement_conflict:{TICKER}" in executor.unknown_reasons


def test_verified_overlap_stays_blocked_if_evidence_disappears(tmp_path):
    path, venue, ledger, executor = scenario(tmp_path)
    with ledger:
        assert executor.reconcile(now=at(31)).clean
        venue.listed = []
        assert f"settlement_evidence_missing:{TICKER}" in executor.reconcile(now=at(32)).unresolved
    ledger, executor = make(path, venue)
    with ledger:
        assert f"settlement_evidence_missing:{TICKER}" in executor.reconcile(now=at(33)).unresolved


def test_paginated_origin_scan_finds_record(tmp_path):
    _, venue, ledger, executor = scenario(tmp_path)
    with ledger:
        pages = {None: ([], "p1"), "p1": ([record()], "p2"), "p2": ([], "p2")}
        venue.settlements_since = lambda cursor: pages[cursor]
        assert executor.reconcile(now=at(31)).clean
        assert len(ledger.settlements()) == 1


def test_origin_scan_page_limit_fails_closed(tmp_path, monkeypatch):
    _, venue, ledger, executor = scenario(tmp_path)
    with ledger:
        monkeypatch.setattr(executor_module, "MAX_SETTLEMENT_PROOF_PAGES", 2)
        venue.settlements_since = lambda cursor: ([record()], "a" if cursor is None else "b")
        assert "settlements_proof_limit" in executor.reconcile(now=at(31)).unresolved
        assert ledger.settlements() == []
        assert ledger.processed("input") is None


@pytest.mark.parametrize(
    "mode", ["error", "error_after_page", "cycle", "malformed", "unreadable", "conflict"]
)
def test_incomplete_or_ambiguous_listing_never_confirms(tmp_path, mode):
    _, venue, ledger, executor = scenario(tmp_path)
    with ledger:

        def listing(cursor):
            if mode == "error":
                raise ValueError("synthetic expired cursor")
            if mode == "error_after_page":
                if cursor is None:
                    return [record()], "a"
                raise ValueError("synthetic truncated listing")
            if mode == "cycle":
                return [], {None: "a", "a": "b", "b": "a"}[cursor]
            if mode == "malformed":
                return [{"ticker": TICKER}], cursor
            if mode == "unreadable":
                return [UnreadableSettlement(TICKER, "synthetic unreadable")], cursor
            return [record(), record(revenue="4")], cursor

        venue.settlements_since = listing
        assert not executor.reconcile(now=at(31)).clean
        assert ledger.processed("input") is None
        assert ledger.settlements() == []
