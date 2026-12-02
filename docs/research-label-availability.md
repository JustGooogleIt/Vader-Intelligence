# Research label availability policy

Research model fitting now uses `label-availability-strict-v1`. Each label used in a
fold's training data must have a timezone-aware `label_available_at` strictly before
all prediction cutoffs in that fold's test block. All development labels used for
configuration selection, calibration, and final fitting must similarly precede the
first outer-validation cutoff. Symbolic search applies the same rule to its inner
training and validation blocks, and rejects groups divided across those blocks.
The first cutoff means the earliest actual timestamp, not the earliest official date.
Every row in each multi-row group is checked. Equality, missing timestamps, invalid
values, and naive timestamps are refused rather than inferred or dropped.

The fitted artifact records the policy identifier and latest development-label time.
Validation, pod evaluation and historical backtest forecasts refuse artifacts that
lack this policy or have labels too late for the evaluated predictions. Final holdout
scoring also checks that development and validation labels precede the first holdout
cutoff before it writes the holdout ledger. This is a conservative rule for models
selected using validation. The legacy artifacts are not rewritten and must be retrained
for these paths. In-sample development diagnostics or backtests that present a final
model as if it existed at an earlier prediction cutoff are refused.

Pod snapshots are `vi-pod-dataset-v3`; v1 and v2 snapshots must be rebuilt. The new
schema retains the v2 pinned-holdout checks and validates the outer timing boundary on
both build and load. Individual training operations additionally check their own folds.
Dataset bytes and dataset IDs are unchanged; no automatic timestamp repair is made.
Direct `training.fit` and `symbolic_search.fit` callers must provide `validation` rows.

The check relies on the timestamps recorded in the dataset and the model metadata. It
does not establish when a settlement was actually observed, whether the source is
trustworthy, or whether historical features were available at prediction time. It does
not certify arbitrary pod-produced model contents. The dataset's feature construction,
source provenance and the separate [team-history restriction](research-team-history-availability.md)
are independent controls. Synthetic regression cases do not constitute real-market evidence.
