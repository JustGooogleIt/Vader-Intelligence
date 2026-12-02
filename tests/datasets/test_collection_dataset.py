"""Collection-archive dataset (roadmap B2/H). Synthetic: the shipped fixture collected
with an injected transport, and a synthetic history archive for identity and labels."""

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "forecast"))
from _f34 import at, collect, fixture_data
from conftest import response
from history import test_acquire as synthetic

from vader_intelligence.datasets import collection
from vader_intelligence.history.acquire import Acquisition
from vader_intelligence.storage import Store, retrieval_instant, retrieval_text_bound

TICKER = "KXMLBGAME-26SEP271505HOUATH"


def history_archive(path, config, *, acquisitions=1, flip_last=False):
    event = json.loads(
        next(r["body"] for r in fixture_data()["responses"] if r["stage"] == "event")
    )
    markets = []
    for market in event["markets"]:
        markets.append(
            market
            | {
                "status": "finalized",
                "result": "yes" if market["ticker"].endswith("-HOU") else "no",
                "settlement_value_dollars": "1.0000"
                if market["ticker"].endswith("-HOU")
                else "0.0000",
                "settlement_ts": "2026-09-27T22:30:00Z",
            }
        )
    schedule = json.loads(
        next(r["body"] for r in fixture_data()["responses"] if r["stage"] == "schedule")
    )
    game = schedule["dates"][0]["games"][0]
    game["status"] = {"abstractGameState": "Final", "detailedState": "Final", "startTimeTBD": False}
    game["teams"]["away"].update(score=5, isWinner=True)
    game["teams"]["home"].update(score=2, isWinner=False)

    flip = False

    def handler(request):
        path_ = request.url.path.removeprefix("/trade-api/v2")
        if path_ == "/historical/cutoff":
            return response(data={"market_settled_ts": "2026-08-19T00:00:00Z"})
        if path_ == "/historical/markets":
            return response(data={"markets": [], "cursor": ""})
        if path_ == "/markets":
            listed = markets
            if flip:
                listed = [
                    market
                    | {
                        "result": "no" if market["result"] == "yes" else "yes",
                        "settlement_value_dollars": "0.0000"
                        if market["result"] == "yes"
                        else "1.0000",
                    }
                    for market in markets
                ]
            return response(data={"markets": listed, "cursor": ""})
        if request.url.host == "statsapi.mlb.com":
            return response(data=schedule)
        if path_.endswith("/candlesticks"):
            query = parse_qs(request.url.query.decode())
            return response(
                data={
                    "ticker": path_.split("/")[-2],
                    "candlesticks": [synthetic.candle_live(int(query["end_ts"][0]))],
                }
            )
        raise AssertionError(request.url)

    store = Store(path, min_free_bytes=1)
    reader = synthetic.history_reader(store, config, handler)
    try:
        for index in range(acquisitions):
            flip = flip_last and index == acquisitions - 1
            Acquisition(store, reader).run(
                start_date=date(2026, 9, 27), through_date=date(2026, 9, 27)
            )
    finally:
        reader.close()
    return store


def build(collection_db, history_db, *, lineage="synthetic", quote_source="listing"):
    return collection.build(
        collection_db,
        history_db,
        feature_set="fs-market-v1",
        quote_source=quote_source,
        start_date=date(2026, 9, 27),
        through_date=date(2026, 9, 27),
        name="t",
        lineage=lineage,
    )


@pytest.fixture
def archives(store, config, tmp_path):
    collect(store, config, origin=at(18, 3))  # injected transport: synthetic lineage
    history = history_archive(tmp_path / "history.sqlite3", config)
    try:
        yield store.db, history.db
    finally:
        history.close()


def test_rows_use_only_quotes_retrieved_by_the_cutoff_and_label_from_history(archives):
    collection_db, history_db = archives
    manifest, rows = build(collection_db, history_db)
    assert manifest["evidence_kind"] == "synthetic" and manifest["rows"] == 1
    (row,) = rows
    assert row["ticker"] == f"{TICKER}-HOU" and row["y"] == 1
    assert row["cutoff"] == "2026-09-27T18:05:00+00:00"
    assert datetime.fromisoformat(row["inputs"]["last_selected_quote_at"]) <= datetime(
        2026, 9, 27, 18, 5, tzinfo=timezone.utc
    )
    assert row["features"]["mid_c"] is not None
    books_manifest, books = build(collection_db, history_db, quote_source="book")
    assert books_manifest["source"]["quote_source"] == "book"
    assert books[0]["features"]["mid_c"] == pytest.approx(0.645)  # 0.64 bid / 1 - 0.35 ask


def mark_live(db, run_id):
    """Simulate live provenance in disposable synthetic archives, never real evidence."""
    text = db.execute("SELECT provenance_json FROM runs WHERE id=?", (run_id,)).fetchone()[0]
    provenance = json.loads(text)
    provenance["tool_configuration"]["source_lineage"] = "live"
    db.execute("UPDATE runs SET provenance_json=? WHERE id=?", (json.dumps(provenance), run_id))
    db.commit()


def test_live_lineage_never_admits_synthetic_collection(archives):
    collection_db, history_db = archives
    mark_live(history_db, history_db.execute("SELECT id FROM runs").fetchone()[0])
    manifest, rows = build(collection_db, history_db, lineage="live")
    assert manifest["evidence_kind"] == "archived_collection" and rows == []
    assert manifest["exclusions"] == {"no_listing_before_cutoff": 1}


def test_live_collection_rejects_synthetic_history(archives):
    collection_db, history_db = archives
    mark_live(collection_db, collection_db.execute("SELECT id FROM runs").fetchone()[0])
    with pytest.raises(ValueError, match="synthetic history"):
        build(collection_db, history_db, lineage="live")


def test_live_collection_rejects_mixed_history(store, config, tmp_path, monkeypatch):
    collect(store, config, origin=at(18, 3))
    mark_live(store.db, store.db.execute("SELECT id FROM runs").fetchone()[0])
    history = history_archive(tmp_path / "mixed.sqlite3", config, acquisitions=2, flip_last=True)
    try:
        mark_live(history.db, history.db.execute("SELECT id FROM runs ORDER BY rowid").fetchone()[0])
        # Simulate the old unchecked path: the latest synthetic record overrides the live one.
        with monkeypatch.context() as patch:
            patch.setattr(collection, "_history_evidence_kind", lambda db, lineage: "unchecked")
            manifest, rows = build(store.db, history.db, lineage="live")
        assert manifest["evidence_kind"] == "archived_collection" and rows[0]["y"] == 0
        fetch_run = history.db.execute(
            "SELECT q.run_id FROM fetches f JOIN requests q ON q.id=f.request_id WHERE f.id=?",
            (rows[0]["inputs"]["label_fetch"],),
        ).fetchone()[0]
        from vader_intelligence.forecast.references import run_source_mode

        assert run_source_mode(history.db, fetch_run) == "synthetic"
        with pytest.raises(ValueError, match="mixes live and synthetic"):
            build(store.db, history.db, lineage="live")
    finally:
        history.close()


def test_live_collection_with_live_history_keeps_provenance(archives):
    collection_db, history_db = archives
    mark_live(collection_db, collection_db.execute("SELECT id FROM runs").fetchone()[0])
    mark_live(history_db, history_db.execute("SELECT id FROM runs").fetchone()[0])
    manifest, rows = build(collection_db, history_db, lineage="live")
    assert manifest["evidence_kind"] == "archived_collection" and len(rows) == 1
    assert manifest["source"]["history_evidence_kind"] == "historical_retrieval"


def test_synthetic_collection_with_live_history_stays_synthetic(archives):
    collection_db, history_db = archives
    mark_live(history_db, history_db.execute("SELECT id FROM runs").fetchone()[0])
    manifest, rows = build(collection_db, history_db)
    assert manifest["evidence_kind"] == "synthetic" and len(rows) == 1
    assert manifest["source"]["history_evidence_kind"] == "historical_retrieval"


def test_history_stages_from_non_acquisition_runs_are_refused(archives):
    collection_db, history_db = archives
    history_db.execute(
        "INSERT INTO runs SELECT 'other', 'collect', started_at, finished_at, status,"
        " provenance_json, summary_json FROM runs LIMIT 1"
    )
    history_db.execute("UPDATE requests SET run_id='other' WHERE stage='hist-schedule'")
    history_db.commit()
    with pytest.raises(ValueError, match="historical-acquire runs"):
        build(collection_db, history_db)


def test_quotes_after_the_cutoff_are_invisible(store, config, tmp_path):
    collect(store, config, origin=at(18, 6))  # every retrieval after C = 18:05
    history = history_archive(tmp_path / "history.sqlite3", config)
    try:
        manifest, rows = build(store.db, history.db)
    finally:
        history.close()
    assert rows == [] and manifest["exclusions"] == {"no_listing_before_cutoff": 1}


def restamp(db, hours):
    """Rewrite every retrieval time as the same instant at another UTC offset."""
    zone = timezone(timedelta(hours=hours))
    for fetch_id, stamp in db.execute(
        "SELECT id, retrieved_at FROM fetches WHERE retrieved_at IS NOT NULL"
    ).fetchall():
        moved = datetime.fromisoformat(stamp).astimezone(zone).isoformat()
        db.execute("UPDATE fetches SET retrieved_at=? WHERE id=?", (moved, fetch_id))
    db.commit()


@pytest.mark.parametrize("hours", [2, -4, 14, -12])
def test_the_cutoff_compares_instants_not_offset_text(store, config, tmp_path, hours):
    """Review F23: a retrieval stamped at a non-UTC offset is admitted by its instant.
    The same archive at any offset yields exactly the UTC-stamped rows."""
    collect(store, config, origin=at(18, 3))  # every retrieval before C = 18:05Z
    history = history_archive(tmp_path / "history.sqlite3", config)
    try:
        utc_manifest, utc_rows = build(store.db, history.db)
        restamp(store.db, hours)
        manifest, rows = build(store.db, history.db)
    finally:
        history.close()
    assert len(utc_rows) == 1 and manifest["rows"] == 1
    assert manifest["exclusions"] == utc_manifest["exclusions"]
    assert rows[0]["features"] == utc_rows[0]["features"]
    assert (
        rows[0]["inputs"]["selected_quote_fetches"]
        == utc_rows[0]["inputs"]["selected_quote_fetches"]
    )


@pytest.mark.parametrize("hours", [-4, -12])
def test_a_retrieval_after_the_cutoff_stays_invisible_at_any_offset(store, config, tmp_path, hours):
    """Review F23: 14:06-04:00 is 18:06Z, after C = 18:05Z, although its text sorts first."""
    collect(store, config, origin=at(18, 6))
    restamp(store.db, hours)
    history = history_archive(tmp_path / "history.sqlite3", config)
    try:
        manifest, rows = build(store.db, history.db)
    finally:
        history.close()
    assert rows == [] and manifest["exclusions"] == {"no_listing_before_cutoff": 1}


def test_the_retrieval_text_prefilter_never_drops_an_instant_inside_the_window():
    """The SQL text bound is a superset at every offset Python can represent."""
    edge = datetime(2026, 9, 27, 18, 5, tzinfo=timezone.utc)
    upper = retrieval_text_bound(edge, "upper")
    lower = retrieval_text_bound(edge, "lower")
    for minutes in (-(24 * 60 - 1), -12 * 60, -4 * 60, 0, 2 * 60, 14 * 60, 24 * 60 - 1):
        for moment in (edge, edge.replace(microsecond=999999)):
            stamp = moment.astimezone(timezone(timedelta(minutes=minutes))).isoformat()
            assert lower <= stamp <= upper
            assert retrieval_instant(stamp) == moment
    assert retrieval_instant("2026-09-27T18:05:00") is None  # no offset: never placed
    assert retrieval_instant("TBD") is None and retrieval_instant(None) is None
