# Qualia safety review and continuation, 2026-12-02

## Status and boundaries

The repository's inspected `main` was `88a4d1daae08cc5e3dc354777cc1e1e81f586ef4` (merged PR #50). The work below is on separate, **unmerged feature branches**, not a single tested integration. Do not merge or deploy them until the review gates below are resolved. No production service, archive, configuration, holdout or live trading was touched during this work. All newly reported experiments used synthetic data or disposable test archives. They do not show a predictive edge, executable profitability, or live-exchange behavior.

GitHub read access worked, but Git push returned HTTP 403 for all four feature branch snapshots. The GitHub repository metadata reported that the account has push privileges; that does not establish that the credential used for this session has the necessary write scope. At this handoff no branch was pushed and no GitHub PR was created. Preserve the local git commits or the accompanying bundles and arrange a credential with repository contents and pull-request write permission before publishing.

## Branches and committed scope

All branches start at the main commit above; their commits are independent except where noted. The scope and results below refer to the stated commit, not later uncommitted work.

| Branch | Committed tip | Contents |
| --- | --- | --- |
| `fix/cohort-coverage` | `99aa881c2cc79532f8041ea3fbdef4b77f0134c3` before this handoff commit | Stacked equity-history guard (`3dcefac`), cohort coverage isolation (`30093d8`, evaluation-v4), and journal/source attribution (`99aa881`, evaluation-v5). **A later v5 source-binding defect remains open; do not merge.** |
| `fix/history-source-lineage` | `2f238e6475d13fb61c6463df15547b9f1f4b30af` | Stacks `2f4ce2b` and `2f238e6`; fails closed on mixed or foreign source lineage in collection and history-only dataset builders, including candles. Existing registered datasets are unchanged. |
| `fix/research-label-availability` | `e538bf2fc26691f099270066e0ea18255590a915` | Stacks `9361182` and `e538bf2`; checks label times at research split/fold boundaries and refuses unsupported team-result features. Legacy snapshots/models and prior full-feature research paths require rebuilding or are refused; see the code and tests before adopting. |
| `fix/durable-fill-reconciliation` | `5ba38345d46df4328cf25fe8f96baf95f6d77ea1` | Stacks durable fill obligations, terminal-event deferral, settlement guards, strict equivalent identities and fresh listing proof. Independent review found missing-listing and cursor-revision gaps at the earlier `3abbe2c`; the later checkpoint addresses the tested cases but **requires independent exact-commit review; do not merge or deploy**. |

The execution branch has its own detailed operational notes at `docs/handoffs/fill-reconciliation-safety.md` on that branch. Its worktree was clean at checkpoint `5ba3834`; check it again before publishing if work has continued.

## Findings requiring resolution

1. **Cohort v5 binding-source bypass.** An independently reproduced synthetic test creates a binding revision that names an unrelated complete discovery pass with no eligible row for the game and no witness receipt. The v5 journal accepts it, normal evaluation counts the game in that other collector cohort, and integrity verification passes. The regression is saved as `docs/reviews/qualia-20261202/test_v5_adversarial.py` on this branch. A follow-up must check pass completeness, trusted witness/namespace/mode, actual eligibility and binding evidence; version acceptance semantics rather than silently reinterpreting any retained v5 records.
2. **Research timing is not proof of availability.** Recorded Kalshi settlement timestamps are provider assertions, not independent evidence of when a label was observable. A reviewer also identified a possible gap in cutoff reconstruction and `forecast/forecasters.py`: legacy or temporally incompatible model artifacts may bypass the new research training guard. That reviewer had not completed a full reproduction at handoff; do not claim the entire inference path is cleared. No real holdout was consumed.
3. **Team results are not point-in-time evidence.** Both dataset builders admitted a synthetic postponed game's future result when only its earlier official date was checked. The research branch refuses affected team-feature generation and protected uses rather than guessing result availability. A future implementation needs an explicitly versioned, source-backed as-of result design.
4. **Settlement source proof requires independent review.** At `3abbe2c`, a synthetic independent paper gateway's empty settlement listing could still lead to settlement/checkpoint confirmation from matching balance and positions; with zero holdings an opposite hidden outcome was not detected. An incremental cursor also hid a changed record visible on origin replay. The later `5ba3834` checkpoint requires bounded fresh origin proof for listing-capable independent paper gateways and blocks absent or conflicting evidence in the author's synthetic tests. It has not received independent exact-commit review. These are adapter simulations, not observations of Kalshi; origin replay still depends on the venue exposing retained records and cannot guarantee discovery of omitted revisions.
5. **Rollback is unsafe without an enforced version boundary.** In a two-process synthetic test, the original older executor reopened a ledger containing new unconfirmed terminal/fill-obligation records and accepted a new order while the venue views lagged. Older binaries do not interpret the new keys. Do not run old executors against a ledger using these guards; develop and review an enforceable compatibility gate or process-isolation procedure before rollout.
6. **Some loss and settlement guarantees are still missing.** The equity guard only requires an as-of history point; it does not prove history completeness, freshness, provenance, UTC day-start coverage or true high-water mark. A nested live settlement call inside a caller transaction refuses the operation before persisting the documented kill switch. Existing settled ledgers with stranded fills need a separate correction procedure. All-venue-views-lag and non-atomic external reads cannot be resolved by treating matching snapshots as proof of a complete venue history.
7. **Historical data already registered is not repaired.** Identify and quarantine/rebuild affected datasets and models under reviewed rules; do not relabel synthetic, reconstruction or previously generated records as prospective evidence. No model profitability claim follows from these changes.

## Verification actually performed

- Baseline `main`: Ruff lint and format checks passed. A full offline pytest run was interrupted after slow progress and an observed failure; the likely pause-budget test passed alone, so the original failure and its cause remain unconfirmed. Do not call the baseline suite clean.
- Cohort candidate `99aa881`: 181 passed and 2 skipped across synthetic evaluation, research-report and record-contract tests; 11 additional focused v5/compatibility checks passed. An actual synthetic `evaluation-v3` archive produced by unchanged main was reopened and passed integrity verification under the newer reader. This does not clear the independently reproduced v5 defect above.
- History-lineage candidate `2f238e6`: 78 synthetic dataset/acquisition tests passed; lint and formatting passed. A foreign fixture run was shown to override a later label under the old history-only path; the new guard rejects it. Collection-only branch review independently reran 28 relevant tests.
- Research candidate `e538bf2`: 436 synthetic model, dataset, pod and forecast tests passed; lint/format passed. Strict label guards also passed targeted registry and pod-worker tests. The reviewer had not finished checking all inference and artifact paths.
- Execution candidate `5ba3834`: the author reported 338 synthetic trading tests, 44 focused settlement tests, and repository Ruff passing. Earlier exact-commit independent reviews passed 22 terminal and 46 settlement/simulator tests, then found listing/cursor gaps in `3abbe2c`. The later candidate has not yet received independent exact-commit review. The tests make no live venue claim.

## Continuation sequence

1. Resume the paused cohort and research reviewers and finish their independent findings. Do not bypass their review gates. The v5 adversarial test and timing-inference concern are unresolved.
2. Independently review execution listing-evidence checkpoint `5ba3834`. Check current branch status and exact commit before publishing; don't accidentally commit half-written work.
3. Repair the v5 binding-source bypass in a new explicitly versioned evaluator, with append and integrity/replay tests and legacy archive tests. Fail closed for ambiguous binding revisions until a defensible as-of policy exists.
4. Review the label-timing artifact/inference paths, then establish a point-in-time source for team features or continue refusing them. Quarantine affected existing datasets and artifacts rather than overwriting history.
5. In a fresh integration branch, combine reviewed commits, resolve overlapping dataset-builder edits, and run synthetic end-to-end and packaging tests. State each test's exact commit and distinguish observed failures, skips and platform limitations. Obtain independent review and required checks before any merge.
6. Keep real submission disabled. Production archive migration, deployment, real orders, money movement, paid services and external API spending remain unauthorized without separate explicit approval.

## Reproduction notes

Run tests in a private environment from the relevant branch with `uv sync --locked`; synthetic test fixtures must stay separate from operational databases. The review tests under `docs/reviews/qualia-20261202/` deliberately assert defects on the named vulnerable commits, so they should be treated as adversarial probes rather than ordinary green regression tests. The compatibility probe creates an explicitly synthetic database from unchanged main and opens it read-only with a later evaluator; it does not migrate a production archive.

The feature branches were not combined at handoff. If applying exported bundles, first fetch the exact main base into a new checkout and verify bundle prerequisites; use separate temporary branches. Never force-push or overwrite an operator's local database or credentials.
