import json

pytest_plugins = ["conftest"]

from test_materialization import (
    PROTO, at, collect, evaluate_at, other_cohort_abstention, tick_at, to_schema4,
)
from vader_intelligence.forecast import journal


def test_binding_source_pass_cannot_be_reassigned_to_an_empty_cohort(store, config):
    to_schema4(store)
    collect(store, config, origin=at(18, 3))
    tick_at(store, PROTO, at(18, 3, 30))
    original_id, raw = store.db.execute(
        "SELECT id, payload_json FROM forecast_bindings"
    ).fetchone()
    binding = json.loads(raw)
    fake_cohort = other_cohort_abstention(store)
    source_id = store.db.execute(
        "SELECT id FROM discovery_passes WHERE json_extract(payload_json,'$.config_hash')=?",
        (fake_cohort,),
    ).fetchone()[0]
    assert store.db.execute(
        "SELECT COUNT(*) FROM eligibility e JOIN discovery_passes p ON e.run_id=p.run_id "
        "WHERE p.id=? AND e.game_id=?", (source_id, binding["game_id"]),
    ).fetchone()[0] == 0
    assert store.db.execute(
        "SELECT COUNT(*) FROM forecast_receipts WHERE discovery_id=?", (source_id,)
    ).fetchone()[0] == 0
    binding["revision"] += 1
    binding["previous_id"] = original_id
    binding["manifest"]["source_pass_id"] = source_id
    new_id = journal.append(store.db, "forecast_bindings", binding)
    assert new_id != original_id
    result = evaluate_at(
        store, at(23, 40), view="forward-shadow", collector_config_hash=fake_cohort
    )
    rows = [json.loads(r[0]) for r in store.db.execute(
        "SELECT payload_json FROM evaluation_items WHERE evaluation_id=?", (result["evaluation_id"],)
    )]
    injected = [r for r in rows if r["game_id"] == binding["game_id"]]
    assert len(injected) == 1 and injected[0]["cutoff_status"] == "unattempted"
    assert store.verify_integrity() == []
    print("ACCEPTED_UNWITNESSED_EMPTY_PASS", source_id, "BINDING", new_id)
