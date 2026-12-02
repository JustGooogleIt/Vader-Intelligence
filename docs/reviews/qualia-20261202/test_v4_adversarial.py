import json

pytest_plugins = ["conftest"]

from dataclasses import replace

from test_materialization import (
    PROTO, Clock, at, collect, evaluate_at, fixture_data, forward_slice, reader_for, tick_at,
    to_schema4,
)
from test_collector import handler_for
from vader_intelligence.collector import Collector
from vader_intelligence.evaluation.service import evaluate
from vader_intelligence.forecast import journal
from vader_intelligence.forecast.witness import witness


def test_evaluation_cannot_claim_another_collector(store, config):
    forward_slice(store, config)
    original = evaluate_at(store, at(23, 40), view="forward-shadow")
    payload = json.loads(store.db.execute(
        "SELECT payload_json FROM evaluation_runs WHERE id=?", (original["evaluation_id"],)
    ).fetchone()[0])
    items = [json.loads(row[0]) for row in store.db.execute(
        "SELECT payload_json FROM evaluation_items WHERE evaluation_id=? ORDER BY opportunity_key",
        (original["evaluation_id"],),
    )]
    for item in items:
        del item["evaluation_id"]
    actual = payload["report"]["collector_config_hash"]
    fake = "f" * 64 if actual != "f" * 64 else "e" * 64
    payload["report"]["collector_config_hash"] = fake
    new_id = journal.append_evaluation(store.db, payload, items)
    assert new_id != original["evaluation_id"]
    assert store.verify_integrity() == []
    print("ACTUAL_COLLECTOR", actual, "ASSERTED_COLLECTOR", fake, "ACCEPTED", new_id)


def test_binding_revision_breaks_evaluation(store, config):
    to_schema4(store)
    collect(store, config, origin=at(18, 3))
    tick_at(store, PROTO, at(18, 3, 30))
    row = store.db.execute("SELECT id, payload_json FROM forecast_bindings").fetchone()
    binding = json.loads(row[1])
    binding["revision"] += 1
    binding["previous_id"] = row[0]
    binding["reasons"] = ["synthetic_revision"]
    next_id = journal.append(store.db, "forecast_bindings", binding)
    assert next_id != row[0]
    assert store.verify_integrity() == []
    import pytest
    with pytest.raises(ValueError, match="duplicate evaluation opportunity"):
        evaluate_at(store, at(23, 40), view="forward-shadow")
    print("VALID_BINDING_REVISIONS", row[0], next_id, "EVALUATION_REFUSED_DUPLICATE")


def test_synthetic_binding_prevents_live_cohort_selection(store, config):
    # Offline-only simulation: relabel a fixture reader as live in a disposable database.
    to_schema4(store)
    collect(store, config, origin=at(18, 3))
    tick_at(store, PROTO, at(18, 3, 30))
    live_config = replace(config, max_pages=config.max_pages + 1)
    clock = Clock()
    clock.origin = at(18, 4)
    handler, _, _ = handler_for(fixture_data())
    reader = reader_for(store, live_config, handler, clock)
    reader.live = True
    try:
        Collector(store, reader, live_config).run()
    finally:
        reader.close()
    witness(store, namespace=PROTO.observer_namespace)
    pass_row = store.db.execute(
        "SELECT payload_json FROM discovery_passes WHERE json_extract(payload_json,'$.mode')="
        "'forward_shadow'"
    ).fetchone()
    live_hash = json.loads(pass_row[0])["config_hash"]
    assert store.db.execute(
        "SELECT COUNT(*) FROM forecast_receipts r JOIN discovery_passes p ON p.id=r.discovery_id "
        "WHERE json_extract(p.payload_json,'$.mode')='forward_shadow' "
        "AND json_extract(r.payload_json,'$.mode')='forward_shadow'"
    ).fetchone()[0] == 1
    import pytest
    with pytest.raises(ValueError, match="no decision or witnessed pass"):
        evaluate(store, PROTO, view="forward-shadow", outcomes_as_of=at(23, 30),
                 collector_config_hash=live_hash)
    print("LIVE_PASS_WITNESSED_BUT_EVALUATION_REJECTED", live_hash)
