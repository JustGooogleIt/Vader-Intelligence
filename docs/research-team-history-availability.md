# Team-history feature generation

`fs-full-v1` and `fs-full-v2` include version 1 team-result features. Their existing
implementation filters results by official date, but an earlier official date does not
prove that a postponed or suspended game had finished before the next prediction. Both
the historical and collection dataset builders can otherwise include a future result.
The builders and the shared feature computation entry point therefore refuse any set
containing a `team` feature. This restriction applies to synthetic and live-labelled
inputs, including when the archive is empty or a purported timestamp is present.

No existing feature definition, frozen dataset, model artifact, or registry entry is
rewritten. Earlier full-feature datasets and models remain inspectable, but protected
training, snapshot, validation, backtest and holdout paths refuse them because their
historical team values are not established as point-in-time safe. Protected paths also
require feature names and versions to match the named set, so a manifest cannot disguise
team features as a market set. Operators should not interpret prior evaluations as
leak-free without independent verification. The full sets remain marked research-only
and cannot run through the forward forecaster. Market sets remain available and their
feature calculations are unchanged.

A historical schedule archive includes retrieval identifiers and retrieval times, but
its current `schedule` interpretation keeps the latest final-state game entry instead of
selecting and retaining a source-backed final-result observation as of each cutoff.
Neither a prior official date, a scheduled start, a later-retrieved final status nor an
invented game duration proves when the result was available. This refusal does not assert
that no archive could ever contain suitable contemporaneous evidence.

A future implementation must define and test a versioned availability contract, retain
verifiable source references and timezone-aware observation instants, reject unknown or
invalid evidence, and compute each prediction from results established before its cutoff.
Such a change requires new feature versions and feature-set names; it must not silently
change the interpretation of version 1 team features. Result-source provenance, history
and collection lineage, feature availability, and labels are separate controls.
