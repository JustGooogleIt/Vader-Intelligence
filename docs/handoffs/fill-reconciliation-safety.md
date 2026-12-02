# Fill reconciliation safety repair

This feature branch is a candidate for review, not a deployment or live-trading authorization.
It uses the existing ledger schema and adds insert-once `fill_obligation:v1:` processed-input
records. When an order lookup reports more cumulative fills than the ledger has ingested,
the executor records that count before further venue reads. Existing reconciled-event counts
are also checked, including on already-terminal orders. Distinct reports use a conservative
high-water mark, so a lower subsequent venue count does not silently resolve a discrepancy.
No historical order event, fill, or projection is rewritten.

Until those obligations are satisfied by durable distinct fills, the executor blocks
risk-increasing orders, defers venue settlement reconciliation, and, for an active order,
defers recording a terminal state so its existing reservation is retained. A successful cancel is sent but
its terminal event is deferred when a known gap remains and the caller receives `pending`.
Terminal stream events are persisted under `terminal_event:v1:` without changing order
state, even if they report zero or omit a count. A matching fresh venue lookup and a clean
fill scan must confirm them before their terminal event is appended. A supported
`filled_quantity` payload is a conservative lower-bound hint, not proof of execution;
malformed, out-of-range or off-grid counts stay unconfirmed for manual investigation.
Different content with the same event ID is refused. Reconciliation begins in an unknown
state so interruption or an unexpected exception cannot leave it clean.

When a gap exists, fills are scanned again from the gateway's initial cursor. The cursor
is committed only after a complete, conflict-free scan with no remaining gaps. Duplicate
fills remain idempotent; contradictory fills, cursor cycles, and incomplete scans fail
closed. This can be costly for long histories and depends on the gateway's ability to
replay old fills. A missing or corrected fill that the venue cannot replay requires manual
investigation and a separately designed correction workflow; this change never fabricates
fills or automatically lowers an observed obligation.

For historical terminal orders, reservations already released by old code are not
retroactively recreated. A recorded missing count nevertheless blocks new buys after the
executor reconciles, including across restarts. Events that contain no cumulative fill
count cannot establish a count, and venue activity never observed by the executor is not
proven absent. The scope is executor-controlled submissions and events, not arbitrary
direct ledger writes. Paper `ingest(settlement=...)` now persists a pending settlement,
processes batch fills first, and does not apply it until venue reconciliation is clean and
that market has no active orders. With an independent paper gateway, the prospective settled
portfolio must match its observed positions and balance before application, and fresh
post-application reads must also match before a durable verification marker is written.
An applied settlement without that marker remains pending across restarts and blocks buys;
its ledger entry cannot be rolled back automatically. Position and balance agreement does
not authenticate the result, especially when zero holdings make multiple outcomes identical;
the caller remains responsible for trustworthy paper settlement inputs. When a paper gateway
also lists the pending settlement, distinct IDs are linked only if ticker, result, value,
source reference, timestamp and non-correction status agree, and the independently listed
counts, payout and fee match the reconstructed pre-settlement ledger. The venue record's full
summary and fingerprint are persisted; changed, corrected or ambiguous records stay blocked.
Only one caller ID is linked per market; later IDs or venue revisions require investigation
rather than automatic equivalence. A listing-capable independent paper gateway must supply a fresh matching record from a bounded,
exhaustive origin replay for every pending or previously linked settlement on every
reconciliation and before each new buy. Missing, expired, malformed, conflicting or incomplete
listings block; a gateway without settlement listings cannot confirm paper settlement. Scans
are limited to 32 pages and 10,000 returned records; the adapter must expose every retained
revision, or raise when history is incomplete. These checks cannot reveal a revision the
venue omits even from origin replay. External venue reads are not atomic with ledger writes. The built-in paper simulator's views are derived from its
ledger and this is only a simulated consistency check, not independent venue evidence. Its
input checkpoint is not acknowledged while pending;
the caller must retry after reconciliation; settlement ingestion inside an existing ledger
transaction is refused before the kill-switch path, because a caller rollback could undo
that write. A nested live refusal does not engage the kill switch: the caller must abort
its transaction and explicitly engage the switch or retry the refusal outside a transaction.
Outside a transaction, direct live `ingest(settlement=...)` is refused and engages the
persistent kill switch: live settlement must use the independently checked venue-settlement
path and an operator must investigate before disengaging the switch.
Settlements recorded before their fills cannot be repaired by this change: the ledger
refuses subsequent fills on a settled market. If every venue view omits a real fill, these
reconciliation checks cannot detect it before settlement; the synthetic regression demonstrates
this limit. Existing reconciled events without a fill-count field fail closed.
Any integration must review callers of `ingest`, the stricter settlement deferral, gateway
history/retention limits and cursor conventions; older binaries do not interpret the new
obligation keys and must not be used to trade against a ledger requiring this guard.
The paper matching engine reconstructs its synthetic venue status from its own persisted,
deterministically identified events and ingested fills; it is not an independent live venue
check. Live adapters must provide an independent authoritative `lookup` and replayable
fills. No production database was migrated or modified.
