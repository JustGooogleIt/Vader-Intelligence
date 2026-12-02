"""Synthetic regressions for the strict research label-availability policy."""

import hashlib
import json
from datetime import timedelta

import pytest

from datasets.test_training import SPLIT, synthetic_dataset
from vader_intelligence.datasets import splits
from vader_intelligence.models import cv
from vader_intelligence.models.artifact import ModelArtifact
from vader_intelligence.pods import snapshot
from vader_intelligence.provenance import json_text
from vader_intelligence.research import label_guard, symbolic_search, training
from vader_intelligence.research.registry import Registry


def register(registry, manifest, rows):
    data = "".join(json_text(row) + "\n" for row in rows).encode()
    return registry.register_dataset(manifest | {"rows_sha256": hashlib.sha256(data).hexdigest()}, rows)


@pytest.fixture
def registry(tmp_path):
    result = Registry(tmp_path / "research")
    try:
        yield result
    finally:
        result.close()


def test_strict_instants_and_every_row_of_a_group():
    labels = [
        {"group": 1, "label_available_at": "2026-05-01T12:00:00+02:00"},
        {"group": 1, "label_available_at": "2026-05-01T10:30:00Z"},
    ]
    predictions = [{"cutoff": "2026-05-01T12:30:00+02:00"}]
    with pytest.raises(ValueError, match="unavailable"):
        label_guard.check(labels, predictions, context="test")
    labels[1]["label_available_at"] = "2026-05-01T10:29:59Z"
    assert label_guard.check(labels, predictions, context="test") == "2026-05-01T10:29:59+00:00"
    for bad in (None, "", "2026-05-01", "not-a-time", "2026-05-01T10:00:00"):
        labels[1]["label_available_at"] = bad
        with pytest.raises(ValueError, match="label_available_at"):
            label_guard.check(labels, predictions, context="test")
    labels[1]["label_available_at"] = "2026-05-01T10:00:00Z"
    predictions[0]["cutoff"] = "2026-05-01T10:30:00"
    with pytest.raises(ValueError, match="cutoff"):
        label_guard.check(labels, predictions, context="test")


def test_registry_training_refuses_fold_label_that_settles_after_fold_cutoff(registry):
    manifest, rows = synthetic_dataset()
    development, validation = splits.development_and_validation(rows, SPLIT)
    _, _, dates, groups = training.matrices(development, ["mid_c"])
    folds = cv.chronological_folds(dates, groups, n_folds=4, embargo_days=SPLIT.embargo_days)
    train_index, test_index = folds[0]
    cutoff = label_guard.first_cutoff([development[i] for i in test_index])
    development[train_index[0]]["label_available_at"] = (cutoff + timedelta(seconds=1)).isoformat()
    assert label_guard.latest_label(development) < label_guard.first_cutoff(validation)
    dataset_id = register(registry, manifest, rows)
    with pytest.raises(ValueError, match="fold 0: label unavailable"):
        training.train(registry, dataset_id, family="logistic", split=SPLIT)


def test_registry_training_refuses_development_label_after_validation_cutoff(registry):
    manifest, rows = synthetic_dataset()
    development, validation = splits.development_and_validation(rows, SPLIT)
    development[0]["label_available_at"] = validation[0]["cutoff"]
    dataset_id = register(registry, manifest, rows)
    with pytest.raises(ValueError, match="final fit and calibration: label unavailable"):
        training.train(registry, dataset_id, family="logistic", split=SPLIT)


def test_symbolic_run_refuses_inner_training_label_before_outer_validation(registry):
    manifest, rows = synthetic_dataset()
    development, validation = splits.development_and_validation(rows, SPLIT)
    train, test, _ = symbolic_search.inner_split(development, 0.25, SPLIT.embargo_days)
    cutoff = label_guard.first_cutoff([development[i] for i in test])
    development[train[0]]["label_available_at"] = (cutoff + timedelta(seconds=1)).isoformat()
    assert label_guard.latest_label(development) < label_guard.first_cutoff(validation)
    dataset_id = register(registry, manifest, rows)
    with pytest.raises(ValueError, match="symbolic inner fit: label unavailable"):
        symbolic_search.run(registry, dataset_id, split=SPLIT)


def test_symbolic_inner_split_refuses_a_group_spanning_train_and_test():
    _, rows = synthetic_dataset()
    development, _ = splits.development_and_validation(rows, SPLIT)
    train, test, _ = symbolic_search.inner_split(development, 0.25, SPLIT.embargo_days)
    development[test[0]]["group"] = development[train[0]]["group"]
    with pytest.raises(ValueError, match="inner split divides a group"):
        symbolic_search.inner_split(development, 0.25, SPLIT.embargo_days)


def test_pod_snapshot_refuses_late_and_legacy_or_tampered_inputs():
    manifest, rows = synthetic_dataset()
    development, validation = splits.development_and_validation(rows, SPLIT)
    development[0]["label_available_at"] = validation[0]["cutoff"]
    with pytest.raises(snapshot.SnapshotRefused, match="label unavailable"):
        snapshot.build(manifest, rows, "synthetic", SPLIT, SPLIT.first_holdout_date)
    development[0]["label_available_at"] = development[0]["official_date"] + "T23:30:00Z"
    payload = json.loads(snapshot.build(manifest, rows, "synthetic", SPLIT, SPLIT.first_holdout_date))
    payload["schema"] = "vi-pod-dataset-v2"
    with pytest.raises(snapshot.SnapshotRefused, match="legacy snapshot"):
        snapshot.load(json_text(payload).encode())
    payload["schema"] = snapshot.SNAPSHOT_SCHEMA
    payload["segments"]["development"][0]["label_available_at"] = None
    with pytest.raises(snapshot.SnapshotRefused, match="label_available_at"):
        snapshot.load(json_text(payload).encode())


def test_holdout_refusal_does_not_consume_ledger(registry):
    manifest, rows = synthetic_dataset()
    _, validation = splits.development_and_validation(rows, SPLIT)
    holdout = splits.holdout_rows(rows, SPLIT)
    validation[0]["label_available_at"] = holdout[0]["cutoff"]
    dataset_id = register(registry, manifest, rows)
    model = training.train(registry, dataset_id, family="logistic", split=SPLIT, max_configs=1)
    with pytest.raises(ValueError, match="holdout selection: label unavailable"):
        training.evaluate_holdout(registry, dataset_id, model["model_id"], SPLIT)
    assert registry.holdout_status(dataset_id, f"from={SPLIT.first_holdout_date}")["untouched"]
    artifact = json.loads(registry.model_artifact(model["model_id"]))
    artifact["training"].pop("label_availability")
    legacy = ModelArtifact.from_dict(artifact)
    with pytest.raises(ValueError, match="lacks verified label-availability"):
        training.validation_metrics(legacy, manifest, validation, seed=0)
