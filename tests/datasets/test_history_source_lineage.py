"""Synthetic archives only: history dataset input lineage must match its label."""

import json
from datetime import date

import pytest
from history import test_acquire as synthetic

from vader_intelligence.datasets import history
from vader_intelligence.history.acquire import Acquisition

DAY = date(2026, 9, 20)
TICKER = "KXMLBGAME-26SEP201310PHINYM-NYM"


def make_dataset(db, *, run_id=None):
    return history.build(
        db,
        feature_set="fs-market-v1",
        start_date=DAY,
        through_date=DAY,
        name="lineage-test",
        run_id=run_id,
    )


def mark_live(db, run_id):
    """Simulate live lineage in a disposable archive; not real market evidence."""
    row = db.execute("SELECT provenance_json FROM runs WHERE id=?", (run_id,)).fetchone()
    provenance = json.loads(row[0])
    provenance["tool_configuration"]["source_lineage"] = "live"
    db.execute("UPDATE runs SET provenance_json=? WHERE id=?", (json.dumps(provenance), run_id))
    db.commit()


def add_flipped_acquisition(store, config):
    original = synthetic.handler_factory([])

    def handler(request):
        result = original(request)
        if request.url.path.endswith("/historical/markets"):
            data = json.loads(result.read())
            for market in data["markets"]:
                market["result"] = "no" if market["result"] == "yes" else "yes"
                market["settlement_value_dollars"] = (
                    "0.0000" if market["result"] == "no" else "1.0000"
                )
            return synthetic.response(data=data)
        return result

    reader = synthetic.history_reader(store, config, handler)
    try:
        return Acquisition(store, reader).run(start_date=DAY, through_date=DAY)["run_id"]
    finally:
        reader.close()


def mixed_foreign_archive(store, config):
    original = synthetic.acquire(store, config, [])
    assert original["status"] == "complete"
    live_run = original["run_id"]
    mark_live(store.db, live_run)
    foreign_run = add_flipped_acquisition(store, config)
    store.db.execute("UPDATE runs SET kind='fixture' WHERE id=?", (foreign_run,))
    store.db.commit()
    return live_run, foreign_run


def test_history_builder_rejects_foreign_run_that_overrides_a_live_label(
    store, config, monkeypatch
):
    live_run, foreign_run = mixed_foreign_archive(store, config)
    from vader_intelligence.history import interpret

    selected = interpret.markets(store.db)[TICKER]
    assert selected["result"] == "no"
    source = store.db.execute(
        "SELECT q.run_id FROM fetches f JOIN requests q ON q.id=f.request_id WHERE f.id=?",
        (selected["fetch_id"],),
    ).fetchone()[0]
    assert source == foreign_run
    assert history.evidence_kind(store.db) == "historical_retrieval"
    with monkeypatch.context() as patch:
        patch.setattr(
            history,
            "validate_history_sources",
            lambda db, run_id=None: history.evidence_kind(db, run_id),
        )
        unsafe_manifest, unsafe_rows = make_dataset(store.db)
    assert unsafe_manifest["evidence_kind"] == "historical_retrieval"
    assert next(r for r in unsafe_rows if r["ticker"] == TICKER)["y"] == 0
    with pytest.raises(ValueError, match="historical-acquire"):
        make_dataset(store.db)
    manifest, rows = make_dataset(store.db, run_id=live_run)
    assert manifest["evidence_kind"] == "historical_retrieval"
    assert next(r for r in rows if r["ticker"] == TICKER)["y"] == 1


def test_explicit_non_acquisition_run_cannot_be_labeled_as_history(store, config):
    _, foreign_run = mixed_foreign_archive(store, config)
    with pytest.raises(ValueError, match="historical-acquire"):
        make_dataset(store.db, run_id=foreign_run)


@pytest.mark.parametrize("stage", ["hist-markets", "hist-settled", "hist-schedule", "hist-candles"])
def test_history_builder_checks_every_consumed_stage(store, config, stage):
    result = synthetic.acquire(store, config, [])
    live_run = result["run_id"]
    mark_live(store.db, live_run)
    store.db.execute(
        "INSERT INTO runs SELECT 'foreign', 'fixture', started_at, finished_at, status,"
        " provenance_json, summary_json FROM runs WHERE id=?",
        (live_run,),
    )
    store.db.execute("UPDATE requests SET run_id='foreign' WHERE stage=?", (stage,))
    store.db.commit()
    with pytest.raises(ValueError, match="historical-acquire"):
        make_dataset(store.db)
