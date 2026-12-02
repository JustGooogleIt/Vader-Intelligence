"""The real pod worker refuses a fold-time label leak on a synthetic snapshot."""

import hashlib
from datetime import timedelta

from datasets.test_training import SPLIT, synthetic_dataset

from vader_intelligence.datasets import splits
from vader_intelligence.models import cv
from vader_intelligence.pods import evaluator
from vader_intelligence.provenance import json_text
from vader_intelligence.research import label_guard, training
from vader_intelligence.research.registry import Registry

from .test_research_pods import submit, train_params


def test_worker_refuses_unsettled_fold_training_label(tmp_path, pods):
    manifest, rows = synthetic_dataset()
    development, validation = splits.development_and_validation(rows, SPLIT)
    _, _, dates, groups = training.matrices(development, ["mid_c"])
    train_index, test_index = cv.chronological_folds(
        dates, groups, n_folds=3, embargo_days=SPLIT.embargo_days
    )[0]
    cutoff = label_guard.first_cutoff([development[i] for i in test_index])
    development[train_index[0]]["label_available_at"] = (cutoff + timedelta(seconds=1)).isoformat()
    assert label_guard.latest_label(development) < label_guard.first_cutoff(validation)
    data = "".join(json_text(row) + "\n" for row in rows).encode()
    manifest = manifest | {"rows_sha256": hashlib.sha256(data).hexdigest()}
    registry = Registry(tmp_path / "research")
    try:
        dataset_id = registry.register_dataset(manifest, rows)
        snapshot_sha = evaluator.snapshot_dataset(pods.store, registry, dataset_id, SPLIT)
        pods.pod("baseline", "baseline_models")
        task = submit(pods, "baseline", "train_model", train_params(snapshot_sha, manifest))
        pods.coordinator().run(max_steps=20000, deadline_seconds=240)
        assert pods.state(task) == "failed"
        assert pods.attempts(task)[0]["reason"] == "DeterministicFailure"
        assert registry.holdout_status(dataset_id, f"from={SPLIT.first_holdout_date}")["untouched"]
    finally:
        registry.close()
