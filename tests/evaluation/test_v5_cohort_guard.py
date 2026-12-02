"""Evaluation-v5 collector-cohort boundaries. All evidence is synthetic."""

import hashlib
import json
from dataclasses import replace

import pytest
from conftest import Clock
from test_collector import handler_for
from test_materialization import (
    PROTO,
    at,
    collect,
    evaluate_at,
    fixture_data,
    forward_slice,
    reader_for,
    tick_at,
    to_schema4,
)

from vader_intelligence.collector import Collector
from vader_intelligence.evaluation.service import evaluate
from vader_intelligence.forecast import journal
from vader_intelligence.forecast.witness import witness


def stored_evaluation(store, evaluation_id):
    payload = json.loads(
        store.db.execute(
            "SELECT payload_json FROM evaluation_runs WHERE id=?", (evaluation_id,)
        ).fetchone()[0]
    )
    items = [
        json.loads(row[0])
        for row in store.db.execute(
            "SELECT payload_json FROM evaluation_items WHERE evaluation_id=? ORDER BY opportunity_key",
            (evaluation_id,),
        )
    ]
    for item in items:
        del item["evaluation_id"]
    return payload, items


def other_hash(actual):
    return "f" * 64 if actual != "f" * 64 else "e" * 64


def test_journal_rejects_decision_with_other_cohort_label(store, config):
    forward_slice(store, config)
    original = evaluate_at(store, at(23, 40), view="forward-shadow")
    payload, items = stored_evaluation(store, original["evaluation_id"])
    payload["report"]["collector_config_hash"] = other_hash(
        payload["report"]["collector_config_hash"]
    )
    with pytest.raises(ValueError, match="collector cohort differs from decision"):
        journal.append_evaluation(store.db, payload, items)
    assert store.db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0] == 1
    assert store.verify_integrity() == []


def test_integrity_detects_forged_cohort_with_recomputed_digests(store, config):
    from vader_intelligence.forecast import contracts

    forward_slice(store, config)
    result = evaluate_at(store, at(23, 40), view="forward-shadow")
    identifier = result["evaluation_id"]
    payload, _ = stored_evaluation(store, identifier)
    payload["report"]["collector_config_hash"] = other_hash(
        payload["report"]["collector_config_hash"]
    )
    encoded = contracts.validate("evaluation_runs", payload)
    key = contracts.key("evaluation_runs", payload)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    trigger = store.db.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='evaluation_runs_no_update'"
    ).fetchone()[0]
    store.db.execute("DROP TRIGGER evaluation_runs_no_update")
    store.db.execute(
        "UPDATE evaluation_runs SET payload_json=?, idempotency_key=?, digest=? WHERE id=?",
        (encoded, key, digest, identifier),
    )
    store.db.execute(trigger)
    errors = store.verify_integrity()
    assert any("evaluation collector cohort differs from decision" in error for error in errors)


def test_journal_rejects_correction_from_another_cohort(store, config):
    forward_slice(store, config)
    original = evaluate_at(store, at(23, 40), view="forward-shadow")
    payload, items = stored_evaluation(store, original["evaluation_id"])
    payload["report"]["collector_config_hash"] = other_hash(
        payload["report"]["collector_config_hash"]
    )
    payload["supersedes_id"] = original["evaluation_id"]
    payload["correction_reason"] = "synthetic-test"
    with pytest.raises(ValueError, match="correction changed collector cohort"):
        journal.append_evaluation(store.db, payload, items)
    assert store.verify_integrity() == []


def test_journal_rejects_unattempted_coverage_from_other_cohort(store, config):
    to_schema4(store)
    collect(store, config, origin=at(18, 3))
    tick_at(store, PROTO, at(18, 3, 30))
    original = evaluate_at(store, at(23, 40), view="forward-shadow")
    payload, items = stored_evaluation(store, original["evaluation_id"])
    assert items[0]["cutoff_status"] == "unattempted"
    payload["report"]["collector_config_hash"] = other_hash(
        payload["report"]["collector_config_hash"]
    )
    with pytest.raises(ValueError, match="unattempted binding belongs to another collector"):
        journal.append_evaluation(store.db, payload, items)
    assert store.verify_integrity() == []


def test_journal_rejects_unbound_coverage_from_other_cohort(store, config):
    from conftest import response

    to_schema4(store)
    data = fixture_data()
    event = json.loads(next(r["body"] for r in data["responses"] if r["stage"] == "event"))
    base, _, _ = handler_for(data)

    def one_bad(request):
        if "/events/" in request.url.path:
            broken = json.loads(json.dumps(event))
            broken["markets"][1]["rules_primary"] = "garbage rule that will not parse"
            return response(data=broken)
        return base(request)

    collect(store, config, origin=at(18, 3), handler=one_bad)
    tick_at(store, PROTO, at(18, 3, 30))
    original = evaluate_at(store, at(23, 40), view="forward-shadow")
    payload, items = stored_evaluation(store, original["evaluation_id"])
    assert items[0]["cutoff_status"] == "no_binding"
    payload["report"]["collector_config_hash"] = other_hash(
        payload["report"]["collector_config_hash"]
    )
    with pytest.raises(ValueError, match="unbound coverage belongs to another collector"):
        journal.append_evaluation(store.db, payload, items)
    assert store.verify_integrity() == []


def test_multiple_binding_revisions_fail_closed_explicitly(store, config):
    to_schema4(store)
    collect(store, config, origin=at(18, 3))
    tick_at(store, PROTO, at(18, 3, 30))
    binding_id, binding_json = store.db.execute(
        "SELECT id, payload_json FROM forecast_bindings"
    ).fetchone()
    binding = json.loads(binding_json)
    binding["revision"] += 1
    binding["previous_id"] = binding_id
    binding["reasons"] = ["synthetic_revision"]
    journal.append(store.db, "forecast_bindings", binding)
    with pytest.raises(ValueError, match="multiple binding revisions require explicit as-of"):
        evaluate_at(store, at(23, 40), view="forward-shadow")
    assert store.verify_integrity() == []


def test_shared_hash_across_live_and_synthetic_modes_is_not_pooled(store, config):
    to_schema4(store)
    collect(store, config, origin=at(18, 3))
    tick_at(store, PROTO, at(18, 3, 30))
    clock = Clock()
    clock.origin = at(18, 4)
    handler, _, _ = handler_for(fixture_data())
    reader = reader_for(store, config, handler, clock)
    reader.live = True  # offline mock transport only
    try:
        Collector(store, reader, config).run()
    finally:
        reader.close()
    witness(store, namespace=PROTO.observer_namespace)
    payload = store.db.execute(
        "SELECT payload_json FROM discovery_passes "
        "WHERE json_extract(payload_json,'$.mode')='forward_shadow'"
    ).fetchone()[0]
    collector_hash = json.loads(payload)["config_hash"]
    with pytest.raises(ValueError, match="mixes record modes"):
        evaluate(
            store,
            PROTO,
            view="forward-shadow",
            outcomes_as_of=at(23, 30),
            collector_config_hash=collector_hash,
        )
    assert store.verify_integrity() == []


def test_live_cohort_selectable_despite_synthetic_binding(store, config):
    # Simulate live lineage on an offline mock transport, never real market evidence.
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
    payload = store.db.execute(
        "SELECT payload_json FROM discovery_passes "
        "WHERE json_extract(payload_json,'$.mode')='forward_shadow'"
    ).fetchone()[0]
    live_hash = json.loads(payload)["config_hash"]
    with pytest.raises(ValueError, match="mixes record modes"):
        evaluate(store, PROTO, view="forward-shadow", outcomes_as_of=at(23, 30))
    result = evaluate(
        store,
        PROTO,
        view="forward-shadow",
        outcomes_as_of=at(23, 30),
        collector_config_hash=live_hash,
    )
    assert result["mode"] == "forward_shadow"
    assert result["report"]["collector_config_hash"] == live_hash
    with pytest.raises(ValueError, match="no decision or witnessed pass"):
        evaluate_at(store, at(23, 40), view="forward-shadow", collector_config_hash=live_hash)
    assert store.verify_integrity() == []
