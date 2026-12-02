"""Synthetic regressions for unavailable historical team results."""

from datetime import date
from types import SimpleNamespace

import pytest
from history import test_acquire as synthetic

from datasets.test_training import SPLIT, synthetic_dataset
from vader_intelligence.datasets import collection, history
from vader_intelligence.features import definitions
from vader_intelligence.history import interpret
from vader_intelligence.pods import snapshot
from vader_intelligence.research import symbolic_search, training
from vader_intelligence.research.registry import Registry

pytest_plugins = ["datasets.test_collection_dataset"]


def inject_late_game(monkeypatch, official, start, away, home):
    original = interpret.schedule

    def schedule(*args, **kwargs):
        games = original(*args, **kwargs)
        later = synthetic.game(987654321, away, home, start, official=official)
        later["_retrieved_at"] = "2026-10-19T05:00:00Z"
        return games | {later["gamePk"]: later}

    monkeypatch.setattr(interpret, "schedule", schedule)


def test_history_builder_leaks_postponed_result(store, config, monkeypatch):
    # Disable the new gate only to reproduce the old builder's behavior.
    monkeypatch.setattr(definitions, "require_available_team_history", lambda name: None)
    synthetic.acquire(store, config, [])
    kwargs = dict(
        feature_set="fs-full-v1",
        start_date=date(2026, 9, 20),
        through_date=date(2026, 9, 20),
        name="test",
    )
    _, baseline = history.build(store.db, **kwargs)
    inject_late_game(monkeypatch, "2026-09-19", "2026-09-21T14:00:00-04:00", 143, 121)
    _, leaked = history.build(store.db, **kwargs)
    first = next(r for r in baseline if r["group"] == 900001)
    second = next(r for r in leaked if r["group"] == 900001)
    assert first["features"]["win_pct_diff"] != second["features"]["win_pct_diff"]


def test_collection_builder_leaks_postponed_result(archives, monkeypatch):
    # Disable the new gate only to reproduce the old builder's behavior.
    monkeypatch.setattr(definitions, "require_available_team_history", lambda name: None)
    collection_db, history_db = archives
    kwargs = dict(
        feature_set="fs-full-v1",
        quote_source="listing",
        start_date=date(2026, 9, 27),
        through_date=date(2026, 9, 27),
        name="test",
        lineage="synthetic",
    )
    _, baseline = collection.build(collection_db, history_db, **kwargs)
    inject_late_game(monkeypatch, "2026-09-26", "2026-09-28T14:00:00-04:00", 133, 117)
    _, leaked = collection.build(collection_db, history_db, **kwargs)
    assert baseline[0]["features"]["win_pct_diff"] != leaked[0]["features"]["win_pct_diff"]


@pytest.mark.parametrize("feature_set", ["fs-full-v1", "fs-full-v2"])
def test_history_builder_refuses_team_sets_and_preserves_market(
    store, config, monkeypatch, feature_set
):
    synthetic.acquire(store, config, [])
    kwargs = dict(start_date=date(2026, 9, 20), through_date=date(2026, 9, 20), name="test")
    manifest, baseline = history.build(store.db, feature_set="fs-market-v1", **kwargs)
    assert manifest["evidence_kind"] == "synthetic"
    inject_late_game(monkeypatch, "2026-09-19", "2026-09-21T14:00:00-04:00", 143, 121)
    _, later = history.build(store.db, feature_set="fs-market-v1", **kwargs)
    assert [r["features"] for r in baseline] == [r["features"] for r in later]
    with pytest.raises(ValueError, match="team-history feature generation is unavailable"):
        history.build(store.db, feature_set=feature_set, **kwargs)


@pytest.mark.parametrize("lineage", ["synthetic", "live"])
@pytest.mark.parametrize("feature_set", ["fs-full-v1", "fs-full-v2"])
def test_collection_builder_refuses_team_sets_for_every_lineage(archives, feature_set, lineage):
    collection_db, history_db = archives
    with pytest.raises(ValueError, match="team-history feature generation is unavailable"):
        collection.build(
            collection_db,
            history_db,
            feature_set=feature_set,
            quote_source="listing",
            start_date=date(2026, 9, 27),
            through_date=date(2026, 9, 27),
            name="test",
            lineage=lineage,
        )


@pytest.mark.parametrize(
    "reported_at",
    [
        None,
        "",
        "not-a-time",
        "2026-09-20T16:00:00",
        "2026-09-20T11:30:00-04:00",
        "2026-09-20T17:30:00+01:00",
    ],
)
def test_team_feature_generation_does_not_trust_unverified_timestamps(reported_at):
    # Even a plausible timestamp is not a source-backed final-result observation.
    context = SimpleNamespace(selected_history=(SimpleNamespace(available_at=reported_at),))
    with pytest.raises(ValueError, match="team-history feature generation is unavailable"):
        definitions.compute("fs-full-v1", context)


def test_frozen_full_dataset_is_preserved_but_refused_for_new_research(tmp_path):
    manifest, rows = synthetic_dataset()
    manifest = manifest | {"feature_set": definitions.describe_set("fs-full-v1")}
    registry = Registry(tmp_path / "research")
    try:
        dataset_id = registry.register_dataset(manifest, rows)
        for invoke in (
            lambda: training.train(registry, dataset_id, family="logistic", split=SPLIT),
            lambda: symbolic_search.run(registry, dataset_id, split=SPLIT),
            lambda: snapshot.build(manifest, rows, dataset_id, SPLIT, SPLIT.first_holdout_date),
            lambda: training.evaluate_holdout(registry, dataset_id, "unused", SPLIT),
        ):
            with pytest.raises(ValueError, match="team-history feature generation is unavailable"):
                invoke()
        assert registry.dataset(dataset_id) == manifest
        assert registry.dataset_rows(dataset_id) == rows
        assert registry.holdout_from(dataset_id) is None
    finally:
        registry.close()


def test_market_builders_do_not_read_team_results(archives, monkeypatch):
    collection_db, history_db = archives

    def unexpected(_games):
        raise AssertionError("market-only generation read team results")

    monkeypatch.setattr(history, "team_histories", unexpected)
    monkeypatch.setattr(collection, "team_histories", unexpected)
    day = date(2026, 9, 27)
    history_manifest, _ = history.build(
        history_db, feature_set="fs-market-v1", start_date=day, through_date=day, name="test"
    )
    collection_manifest, rows = collection.build(
        collection_db,
        history_db,
        feature_set="fs-market-v1",
        quote_source="listing",
        start_date=day,
        through_date=day,
        name="test",
        lineage="synthetic",
    )
    assert history_manifest["evidence_kind"] == collection_manifest["evidence_kind"] == "synthetic"
    assert rows


def test_team_features_cannot_be_disguised_as_market_features():
    description = definitions.describe_set("fs-market-v1")
    description["features"].append(definitions.feature_set("fs-full-v1")[-1].describe())
    with pytest.raises(ValueError, match="feature manifest differs"):
        definitions.require_safe_feature_manifest(description)


@pytest.mark.parametrize(
    "evaluate", [training.validation_metrics, symbolic_search.validation_metrics]
)
def test_market_models_cannot_change_feature_set_versions(evaluate):
    manifest, _ = synthetic_dataset()
    artifact = SimpleNamespace(training={"feature_set": "fs-market-v2"})
    with pytest.raises(ValueError, match="different feature sets"):
        evaluate(artifact, manifest, [], seed=0)


def test_full_feature_metadata_remains_research_only():
    for name in ("fs-full-v1", "fs-full-v2"):
        assert definitions.describe_set(name)["forward_capable"] is False
    for name in ("fs-market-v1", "fs-market-v2"):
        assert definitions.describe_set(name)["forward_capable"] is True
