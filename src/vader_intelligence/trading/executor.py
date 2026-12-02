"""The executor: the only caller of an exchange gateway.

Durable order of operations for a placement:

1. one transaction records the intent, the risk decision (approval or rejection), and,
   for an approval, the order and its `submit_requested` event (the reservation starts
   here) — strictly before the gateway is called;
2. `gateway.submit` runs outside any transaction; an exception or timeout is recorded
   as `submit_unknown`, never retried;
3. a second transaction records the gateway's answer.

A crash between 1 and 3 leaves a `pending_submit` order without an outcome; like an
`unknown` one it blocks risk-increasing orders until `reconcile()` has looked the order
up by client order id at the venue (one negative answer is not final for such an order:
see `Executor.reconcile`). A new executor (a restart) reconciles before its first
submission. An intent that already has a decision is never re-evaluated and its order is
never resubmitted.
"""

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import timedelta

from .gateway import (
    CancelResult,
    GatewayEvent,
    SubmitResult,
    UnreadableSettlement,
    VenueSettlement,
    settlement_fingerprint,
)
from .ledger import (
    CHECKPOINT_PREFIX,
    EnvironmentMismatch,
    LedgerConflict,
    LedgerError,
    build_order,
)
from .money import ONE, ZERO, dec, digest, in_exact, nonnegative, on_grid, text, ts_text
from .orders import ABSENT, GATEWAY_SOURCE, Fill, OrderEvent, event_from_dict
from .portfolio import CashEvent, PortfolioError, Settlement, replay
from .risk import Approval, Rejection, RiskContext

MAX_FILL_PAGES = 1000
MAX_SETTLEMENT_PROOF_PAGES = 32
MAX_SETTLEMENT_PROOF_RECORDS = 10000
FILLS_CURSOR = CHECKPOINT_PREFIX + "reconcile:fills_cursor"
# Insert-once evidence of a venue fill count not yet present in the ledger.
FILL_OBLIGATION_PREFIX = "fill_obligation:v1:"
PENDING_TERMINAL_PREFIX = "terminal_event:v1:"
VERIFIED_TERMINAL_PREFIX = "terminal_verified:v1:"
PENDING_SETTLEMENT_PREFIX = "paper_settlement:v1:"
VERIFIED_SETTLEMENT_PREFIX = "paper_settlement_verified:v1:"
SETTLEMENT_OVERLAP_PREFIX = "paper_venue_overlap:v1:"
SETTLEMENTS_CURSOR = CHECKPOINT_PREFIX + "reconcile:settlements_cursor"
# Insert-once processed keys: an operator's acknowledgement that venue settlement records
# (named by `settlement_ack_key`) are resolved outside the executor and may be skipped.
SETTLEMENT_ACK_PREFIX = "settlement_ack:"
# A settlement fingerprint: scheme (`gateway.settlement_fingerprint` / `raw_settlement_fingerprint`)
# and a sha256 hex digest.
FINGERPRINT = re.compile(r"(vs1|raw1):[0-9a-f]{64}\Z")
log = logging.getLogger(__name__)
_VENUE_TERMINAL = ("canceled", "expired", "rejected", "not_found")
# A submission whose outcome was never known is `not_found` only on a negative venue read
# at least this long after the first one (REST reads lag; a create may still be in
# flight), with a clean open-orders sweep in the same reconciliation.
ABSENCE_GRACE_SECONDS = 300


def settlement_ack_key(token, evidence=None):
    """Processed-input key of an operator's acknowledgement of the venue settlement
    records named `token` (a ticker, or the token of an unreadable record). With
    `evidence` (the fingerprints of the records resolved) the key also names that
    evidence, so a token can carry several acknowledgements, each scoped to what the
    operator saw. Without it the key is the legacy form (`settlement_ack:<token>`), which
    the executor no longer treats as covering any record."""
    if evidence is None:
        return SETTLEMENT_ACK_PREFIX + token
    return f"{SETTLEMENT_ACK_PREFIX}{token}:{digest(list(_evidence(evidence)))[:16]}"


def _evidence(evidence):
    """Validated, sorted, distinct settlement fingerprints (a mapping's keys count)."""
    if isinstance(evidence, Mapping):
        evidence = evidence.keys()
    if isinstance(evidence, (str, bytes)) or evidence is None:
        raise ValueError("settlement evidence is a collection of fingerprints")
    items = tuple(evidence)
    if not items or not all(isinstance(v, str) and FINGERPRINT.fullmatch(v) for v in items):
        raise ValueError(
            "an acknowledgement needs the fingerprints (vs1:<sha256> / raw1:<sha256>) of the "
            "records it resolves"
        )
    return tuple(sorted(set(items)))


def acknowledge_settlement(ledger, token, *, actor, note, evidence, at):
    """Record an operator's acknowledgement (insert-once, auditable) that the venue
    settlement records named `token` whose fingerprints are `evidence` (from
    `settlement_evidence`) are resolved outside the executor, which then skips exactly
    those records. A record the venue lists later, or lists with changed content, is not
    covered: it is reconciled like any other and reported until the operator resolves it
    on its own evidence. Positions and balance are still reconciled. Repeating the same
    acknowledgement is a no-op; a different note for the same evidence is refused by
    the ledger (`LedgerConflict`)."""
    if not all(isinstance(v, str) and v.strip() for v in (token, actor, note)):
        raise ValueError("an acknowledgement needs a token, an actor and a note")
    items = _evidence(evidence)
    record = {"actor": actor, "note": note, "token": token, "evidence": list(items)}
    return ledger.mark_processed(settlement_ack_key(token, items), record, at)


def settlement_evidence(gateway, ledger):
    """The venue settlement records the executor reads next, by token:
    `{token: {fingerprint: summary}}`. An operator inspects these, then acknowledges a
    token with the fingerprints (or the whole inner mapping) of the records resolved.
    Reads the venue from the ledger's settlement cursor; records nothing."""
    read = getattr(gateway, "settlements_since", None)
    if read is None:
        return {}
    data = ledger.processed(SETTLEMENTS_CURSOR)
    venue, _ = read(data.get("cursor") if data else None)
    out = {}
    for item in venue:
        if isinstance(item, UnreadableSettlement):
            summaries = {fp: {"error": item.error} for fp in item.fingerprints}
            for record in item.records:
                summaries[settlement_fingerprint(record)] = _settlement_summary(record)
            out[item.token] = summaries
        else:
            out[item.ticker] = {settlement_fingerprint(item): _settlement_summary(item)}
    return out


def _settlement_summary(record):
    return {
        "result": record.result,
        "settlement_value": text(record.settlement_value),
        "yes_count": text(record.yes_count),
        "no_count": text(record.no_count),
        "revenue": text(record.revenue),
        "fee": text(record.fee),
        "settled_at": ts_text(record.settled_at),
        "source_ref": record.source_ref,
    }


@dataclass(frozen=True)
class Placement:
    decision: object
    order: object
    submit: SubmitResult | None
    existing: bool


@dataclass(frozen=True)
class ReconcileReport:
    reconciled: tuple
    unresolved: tuple

    @property
    def clean(self):
        return not self.unresolved


def _resolve(checkpoint):
    return checkpoint() if callable(checkpoint) else checkpoint


class Executor:
    def __init__(
        self,
        ledger,
        gateway,
        engine,
        fee_schedule,
        *,
        absence_grace_seconds=ABSENCE_GRACE_SECONDS,
    ):
        env = ledger.environment
        if gateway.environment != env or engine.environment != env:
            raise EnvironmentMismatch("ledger, gateway and risk engine environments differ")
        grace = absence_grace_seconds
        if isinstance(grace, bool) or not isinstance(grace, int) or grace <= 0:
            raise ValueError("absence_grace_seconds must be a positive integer")
        self.ledger, self.gateway, self.engine = ledger, gateway, engine
        self.fee_schedule = fee_schedule
        self.absence_grace = timedelta(seconds=grace)
        self.source = GATEWAY_SOURCE[env]
        self.unknown_reasons = ()
        self.needs_reconcile = True

    def context(
        self, *, now, market, snapshot, forecast, marks=None, markets=None, equity_history=()
    ):
        limits, version = self.ledger.current_limits()
        return RiskContext(
            environment=self.ledger.environment,
            now=now,
            projection=self.ledger.projection(),
            limits=limits,
            limits_version=version,
            kill_switch_engaged=self.ledger.kill_switch().engaged,
            fee_schedule=self.fee_schedule,
            market=market,
            snapshot=snapshot,
            forecast=forecast,
            marks=dict(marks or {}),
            markets=dict(markets or {}),
            equity_history=tuple(equity_history),
            unknown_state=self.unknown_reasons,
        )

    def place(
        self,
        intent,
        *,
        now,
        market,
        snapshot,
        forecast,
        marks=None,
        markets=None,
        equity_history=(),
        input_key=None,
        checkpoint=None,
    ):
        """Evaluate, record and (if approved) submit one intent. See module docstring."""
        if self.ledger.in_transaction:
            # submit_requested must be durable before the gateway call.
            raise LedgerError("place() must not run inside an open ledger transaction")
        existing = self.ledger.decision_for(intent.intent_id)
        if existing is not None:
            order = None
            if isinstance(existing, Approval):
                order = self.ledger.order_for_approval(existing.approval_id)
            if input_key is not None:
                self.ledger.mark_processed(input_key, _resolve(checkpoint), now)
            return Placement(existing, order, None, True)
        tracked_overlap = intent.action == "buy" and any(
            key.startswith(SETTLEMENT_OVERLAP_PREFIX) for key in self.ledger.processed_inputs()
        )
        if self.needs_reconcile or self.ledger.projection().unknown_flags() or tracked_overlap:
            self.reconcile(now=now)
        ctx = self.context(
            now=now,
            market=market,
            snapshot=snapshot,
            forecast=forecast,
            marks=marks,
            markets=markets,
            equity_history=equity_history,
        )
        decision = self.engine.evaluate(intent, ctx)
        order = None
        with self.ledger.transaction("decision"):
            self.ledger.record_intent(intent)
            self.ledger.record_decision(decision)
            if isinstance(decision, Rejection) and decision.engage_kill_switch:
                if not ctx.kill_switch_engaged:
                    stops = ",".join(r for r in decision.reasons if r.endswith("_stop"))
                    self.ledger.set_kill_switch(True, "auto: " + stops, "risk-engine", now)
            if isinstance(decision, Approval):
                order = build_order(self.ledger.environment, decision, intent, now)
                self.ledger.create_order(order)
                coid = order.client_order_id
                self.ledger.append_event(
                    OrderEvent(f"{coid}:submit_requested", coid, "submit_requested", "local", now)
                )
            if input_key is not None:
                self.ledger.mark_processed(input_key, _resolve(checkpoint), now)
        if order is None:
            return Placement(decision, None, None, False)
        return Placement(decision, order, self._submit(order, now), False)

    def _submit(self, order, now):
        self.ledger.fault_point("submit:before")
        try:
            result = self.gateway.submit(order)
        except Exception as exc:  # outcome unknown: never assume, never retry
            result = SubmitResult("unknown", reason=f"{type(exc).__name__}: {str(exc)[:200]}")
        self.ledger.fault_point("submit:after")
        coid = order.client_order_id
        if result.status == "unknown":
            self.needs_reconcile = True
            event = OrderEvent(
                f"{coid}:submit_unknown",
                coid,
                "submit_unknown",
                "local",
                now,
                payload={"reason": result.reason or "unknown"},
            )
        else:
            event = OrderEvent(
                f"{coid}:submit:{result.status}",
                coid,
                result.status,
                self.source,
                now,
                exchange_order_id=result.exchange_order_id,
                sequence=result.sequence,
                exchange_ts=result.exchange_ts,
                payload={"reason": result.reason} if result.reason else {},
            )
        self.ledger.append_event(event)
        return result

    def cancel(self, client_order_id, *, now):
        """Request a cancel. Returns None when the order is already terminal, unless that
        terminal state came only from reconciliation (`not_found`, an absence the venue
        never confirmed): such an order can still surface and rest at the venue
        (`venue_open_untracked`), so the cancel is sent. A recorded outcome never reopens
        a terminal order."""
        state = self.ledger.projection().orders.get(client_order_id)
        if state is None:
            raise LedgerError(f"unknown order {client_order_id}")
        if not state.active and not self._ended_by_absence(state):
            return None
        n = sum(1 for e in self.ledger.events(client_order_id) if e.kind == "cancel_requested")
        with self.ledger.transaction("cancel"):
            self.ledger.append_event(
                OrderEvent(
                    f"{client_order_id}:cancel_requested:{n + 1}",
                    client_order_id,
                    "cancel_requested",
                    "local",
                    now,
                )
            )
        self.needs_reconcile = True
        try:
            result = self.gateway.cancel(client_order_id)
        except Exception as exc:  # cancel outcome unknown; the reservation stays held
            self.needs_reconcile = True
            return CancelResult("pending", reason=f"{type(exc).__name__}")
        gaps = self._fill_gaps(self.ledger.projection())
        pending = self._pending_terminals()
        if result.status == "canceled" and (client_order_id in gaps or client_order_id in pending):
            # A venue cancellation is not a reconciled ledger outcome while fills or
            # terminal events remain unconfirmed.
            self.needs_reconcile = True
            reason = f"terminal_unconfirmed:{client_order_id}"
            self.unknown_reasons = tuple(sorted(set(self.unknown_reasons) | {reason}))
            return CancelResult("pending", reason=reason, exchange_ts=result.exchange_ts)
        elif result.status == "canceled":
            self.ledger.append_event(
                OrderEvent(
                    f"{client_order_id}:cancel:{n + 1}",
                    client_order_id,
                    "canceled",
                    self.source,
                    now,
                    sequence=result.sequence,
                    exchange_ts=result.exchange_ts,
                    payload={"reason": result.reason or "cancel_requested"},
                )
            )
        return result

    def _ended_by_absence(self, state):
        """Terminal only through a reconciled `not_found`: no venue event ended it."""
        if state.status != "rejected" or state.venue_status != "not_found":
            return False
        ended = ("rejected", "canceled", "expired")
        return not any(e.kind in ended for e in self.ledger.events(state.order.client_order_id))

    def ingest(self, items=(), *, now, settlement=None, input_key=None, checkpoint=None):
        """Record gateway events and fills (and optionally a settlement) atomically.

        Duplicates are idempotent (a gateway event resent later is the same event: its
        receipt time is not part of its identity); a contradiction raises
        `LedgerConflict`. Terminal events and paper settlements remain pending until
        reconciliation, and a pending settlement does not advance `input_key`; callers
        retry it after reconciliation. Direct live settlements engage the kill switch
        and are refused. Batch failures record no input and flag the state unknown.
        """
        if settlement is not None and self.ledger.in_transaction:
            raise LedgerError("settlement ingestion must not run inside a ledger transaction")
        if settlement is not None and self.ledger.environment == "live":
            self.needs_reconcile = True
            self.unknown_reasons = ("direct_settlement_refused",)
            if not self.ledger.kill_switch().engaged:
                self.ledger.set_kill_switch(
                    True, "direct settlement requires venue reconciliation", "executor", now
                )
            raise LedgerError("direct live settlement refused; use venue reconciliation")
        items = tuple(items)
        pending = []
        pending_settlement = False
        if settlement is not None:
            self.needs_reconcile = True
            self.unknown_reasons = tuple(
                sorted(set(self.unknown_reasons) | {"settlement_ingest_incomplete"})
            )
        if any(isinstance(i, GatewayEvent) and i.kind in _VENUE_TERMINAL for i in items):
            self.needs_reconcile = True
            self.unknown_reasons = tuple(
                sorted(set(self.unknown_reasons) | {"terminal_ingest_incomplete"})
            )
        try:
            with self.ledger.transaction("ingest"):
                for item in items:
                    if isinstance(item, Fill):
                        self.ledger.append_fill(item)
                    elif isinstance(item, GatewayEvent):
                        event = self._event(item, now)
                        if item.kind in ("canceled", "expired", "rejected"):
                            if self._queue_terminal(event):
                                pending.append(event.event_id)
                        else:
                            self._append_gateway_event(event)
                    else:
                        raise TypeError("ingest accepts Fill and GatewayEvent items")
                if settlement is not None:
                    pending_settlement = self._queue_paper_settlement(settlement, now)
                if input_key is not None and not pending_settlement:
                    self.ledger.mark_processed(input_key, _resolve(checkpoint), now)
        except (LedgerConflict, EnvironmentMismatch, ValueError, TypeError):
            self.unknown_reasons = tuple(sorted(set(self.unknown_reasons) | {"ingest_conflict"}))
            self.needs_reconcile = True
            raise
        self.unknown_reasons = tuple(
            r
            for r in self.unknown_reasons
            if r not in ("terminal_ingest_incomplete", "settlement_ingest_incomplete")
        )
        if pending_settlement:
            self.unknown_reasons = tuple(
                sorted(
                    set(self.unknown_reasons) | {f"settlement_pending:{settlement.settlement_id}"}
                )
            )
        if pending:
            self.needs_reconcile = True
            self.unknown_reasons = tuple(
                sorted(set(self.unknown_reasons) | {f"terminal_unconfirmed:{v}" for v in pending})
            )

    @staticmethod
    def _same_settlement(left, right):
        return (
            left.supersedes_id is None
            and right.supersedes_id is None
            and (
                left.ticker,
                left.result,
                left.settlement_value,
                left.source_ref,
                left.effective_at,
            )
            == (
                right.ticker,
                right.result,
                right.settlement_value,
                right.source_ref,
                right.effective_at,
            )
        )

    def _paper_alias(self, settlement):
        record = self.ledger.processed(SETTLEMENT_OVERLAP_PREFIX + digest(settlement.ticker))
        if record is None or record["pending_id"] != settlement.settlement_id:
            return None
        canonical = self.ledger.settlement(record["canonical_id"])
        if canonical is None or not self._same_settlement(settlement, canonical):
            raise LedgerConflict("paper settlement alias contradicts recorded history")
        return canonical

    def _queue_paper_settlement(self, settlement, now):
        if not isinstance(settlement, Settlement):
            raise TypeError("settlement must be a Settlement")
        prior = self.ledger.settlement(settlement.settlement_id)
        if prior is not None and prior != settlement:
            raise LedgerConflict("settlement id resent with different content")
        if self.ledger.processed(VERIFIED_SETTLEMENT_PREFIX + digest(settlement.settlement_id)):
            if prior is None and self._paper_alias(settlement) is None:
                raise LedgerConflict("settlement verification without its settlement")
            return False
        data = settlement.to_dict()
        key = PENDING_SETTLEMENT_PREFIX + digest(settlement.settlement_id)
        old = self.ledger.processed(key)
        if old is not None:
            if old != data:
                raise LedgerConflict("settlement id resent with different content")
            return True
        if any(s.ticker == settlement.ticker for s in self._pending_paper_settlements()):
            raise LedgerConflict("another settlement for this market is pending")
        self.ledger.mark_processed(key, data, now)
        return True

    def _pending_paper_settlements(self):
        pending = []
        for key, record in self.ledger.processed_inputs().items():
            if not key.startswith(PENDING_SETTLEMENT_PREFIX):
                continue
            settlement = Settlement(**record["data"])
            prior = self.ledger.settlement(settlement.settlement_id)
            if prior is not None and prior != settlement:
                raise LedgerConflict("settlement id resent with different content")
            verified = self.ledger.processed(
                VERIFIED_SETTLEMENT_PREFIX + digest(settlement.settlement_id)
            )
            if verified is not None and prior is None and self._paper_alias(settlement) is None:
                raise LedgerConflict("settlement verification without its settlement")
            if verified is None:
                pending.append(settlement)
        return pending

    def _queue_terminal(self, event):
        """Durably retain an unverified event without changing the order projection."""
        state = self.ledger.projection().orders.get(event.client_order_id)
        if state is None or not state.submit_requested:
            raise LedgerConflict("terminal event for an unknown or unsubmitted order")
        prior = next((e for e in self.ledger.events() if e.event_id == event.event_id), None)
        if prior is not None and replace(prior, received_at=event.received_at) != event:
            raise LedgerConflict(f"event {event.event_id} resent with different content")
        if self.ledger.processed(VERIFIED_TERMINAL_PREFIX + digest(event.event_id)) is not None:
            return False
        data = event.to_dict()
        data.pop("received_at")
        key = PENDING_TERMINAL_PREFIX + digest(event.event_id)
        old = self.ledger.processed(key)
        if old is not None:
            if old["event"] != data:
                raise LedgerConflict(f"event {event.event_id} resent with different content")
            return True
        hint, invalid = None, False
        if "filled_quantity" in event.payload:
            try:
                hint = nonnegative(event.payload["filled_quantity"], "filled_quantity")
                invalid = hint > state.order.quantity or not on_grid(hint, state.order.qty_step)
            except (ValueError, TypeError):
                invalid = True
        record = {
            "event": data,
            "hint": text(hint) if hint is not None else None,
            "invalid": invalid,
        }
        self.ledger.mark_processed(key, record, event.received_at)
        if hint is not None and hint > state.filled_quantity:
            self._record_fill_obligation(event.client_order_id, hint, event.received_at)
        return True

    def _pending_terminals(self):
        """Pending terminal events remain durable until a verification marker exists."""
        recorded = {e.event_id: e for e in self.ledger.events()}
        pending = {}
        for key, record in self.ledger.processed_inputs().items():
            if not key.startswith(PENDING_TERMINAL_PREFIX):
                continue
            data = record["data"]
            event = event_from_dict({**data["event"], "received_at": record["at"]})
            prior = recorded.get(event.event_id)
            if prior is not None and replace(prior, received_at=event.received_at) != event:
                raise LedgerConflict(f"event {event.event_id} resent with different content")
            if self.ledger.processed(VERIFIED_TERMINAL_PREFIX + digest(event.event_id)) is not None:
                continue
            pending.setdefault(event.client_order_id, []).append((event, data))
        return pending

    def _append_gateway_event(self, event):
        """Append a gateway event; an identical earlier copy (receipt time aside) is a
        no-op, a different one with the same id is a contradiction."""
        prior = next(
            (e for e in self.ledger.events(event.client_order_id) if e.event_id == event.event_id),
            None,
        )
        if prior is None:
            self.ledger.append_event(event)
        elif replace(prior, received_at=event.received_at) != event:
            raise LedgerConflict(f"event {event.event_id} resent with different content")

    def _event(self, item, now):
        return OrderEvent(
            item.event_id,
            item.client_order_id,
            item.kind,
            self.source,
            now,
            exchange_order_id=item.exchange_order_id,
            sequence=item.sequence,
            exchange_ts=item.exchange_ts,
            payload=item.payload,
        )

    def reconcile(self, *, now):
        """Resolve submissions, fetch missed fills, record venue settlements (gateways
        that report them), compare open orders, positions and balance.

        One negative venue read never resolves a submission whose outcome was never known
        (`unknown`, or `pending_submit` without an outcome). A negative read (`lookup`
        returns None, and the open-orders sweep of the same reconciliation was read and
        does not list the order) is recorded once as an `absent` reconciliation: the
        order stays unknown and keeps its reservation. It becomes `not_found` (terminal)
        only on another negative read at least `absence_grace_seconds` after the first.
        Until then it is reported `absence_unconfirmed:<coid>`. A None for any other
        order is not taken as final while the sweep lists the order or failed. A
        venue-open order that is not an active ledger order is reported
        `venue_open_untracked:<client id>` (`Executor.cancel` can still cancel one that
        ended only by absence).

        Mismatches and venue failures become `unknown_reasons`, which block
        risk-increasing orders until a later reconciliation is clean.
        """
        # An interruption or unexpected exception must not leave the previous clean state.
        self.needs_reconcile = True
        self.unknown_reasons = ("reconciliation_incomplete",)
        ledger, reasons, reconciled, pending_terminal = self.ledger, [], [], {}
        terminal_events = self._pending_terminals()
        confirmed = {}
        projection = ledger.projection()
        venue_open, sweep_reasons = self._sweep_open_orders(projection)
        reasons.extend(sweep_reasons)
        for coid, state in sorted(projection.orders.items()):
            if not state.active and coid not in terminal_events:
                continue
            if state.status == "new":
                with ledger.transaction("reconcile"):
                    ledger.append_event(
                        OrderEvent(
                            f"{coid}:never_submitted",
                            coid,
                            "canceled",
                            "local",
                            now,
                            payload={"reason": "never_submitted"},
                        )
                    )
                reconciled.append(coid)
                continue
            unresolved = state.status == "pending_submit" and not state.submit_outcome
            try:
                venue = self.gateway.lookup(coid)
            except Exception:
                if unresolved:
                    ledger.append_event(self._unknown(coid, now))
                reasons.append(f"lookup_failed:{coid}")
                continue
            if venue is not None and venue.client_order_id != coid:
                reasons.append(f"lookup_mismatch:{coid}")
                continue
            status = venue.status if venue is not None else "not_found"
            filled = venue.filled_quantity if venue is not None else ZERO
            pending_events = terminal_events.get(coid, ())
            if pending_events and venue is not None:
                confirmed[coid] = all(
                    not data["invalid"]
                    and status == event.kind
                    and (data["hint"] is None or filled >= dec(data["hint"]))
                    for event, data in pending_events
                )
            payload = {"status": status, "filled_quantity": text(filled)}
            if pending_events and confirmed.get(coid):
                event_reason = pending_events[0][0].payload.get("reason")
                if isinstance(event_reason, str) and event_reason:
                    payload["reason"] = event_reason
            if venue is None and pending_events:
                continue
            if venue is None:
                awaiting = state.status == "unknown" or unresolved
                since = self._absent_since(coid) if awaiting else None
                listed = venue_open is None or coid in venue_open
                final = not listed and (
                    not awaiting or (since is not None and now - since >= self.absence_grace)
                )
                if not final:
                    reasons.append(f"absence_unconfirmed:{coid}")
                    if awaiting and since is None and not listed:  # first negative read
                        absent = {"status": ABSENT, "filled_quantity": text(ZERO)}
                        self._record_reconciled(coid, now, absent, None, unresolved)
                        reconciled.append(coid)
                    elif unresolved:
                        ledger.append_event(self._unknown(coid, now))
                    continue
                if since is not None:
                    payload["absent_since"] = ts_text(since)
            if filled > state.filled_quantity:
                self._record_fill_obligation(coid, filled, now)
            if pending_events and not confirmed.get(coid):
                continue
            changed = status in _VENUE_TERMINAL or (
                status == "open" and state.status == "pending_submit"
            )
            if state.status == "unknown" or unresolved or changed:
                exchange_order_id = venue.exchange_order_id if venue else None
                if status in _VENUE_TERMINAL:
                    # Do not release a reservation before the reported fills are durable.
                    pending_terminal[coid] = (payload, exchange_order_id, unresolved)
                else:
                    self._record_reconciled(coid, now, payload, exchange_order_id, unresolved)
                    reconciled.append(coid)
        gaps = self._fill_gaps(ledger.projection())
        fill_reasons, cursor = self._reconcile_fills(replay=bool(gaps))
        reasons.extend(fill_reasons)
        projection = ledger.projection()
        gaps = self._fill_gaps(projection)
        reasons.extend(f"fills_missing:{coid}" for coid in sorted(gaps))
        if not fill_reasons and not gaps:
            if cursor != (ledger.processed(FILLS_CURSOR) or {}).get("cursor"):
                ledger.set_checkpoint(FILLS_CURSOR, {"cursor": cursor}, now)
            for coid, (payload, exchange_order_id, unresolved) in pending_terminal.items():
                with ledger.transaction("terminal_confirmation"):
                    self._record_reconciled(coid, now, payload, exchange_order_id, unresolved)
                    if confirmed.get(coid):
                        for event, _ in terminal_events.get(coid, ()):
                            self._append_gateway_event(event)
                            ledger.mark_processed(
                                VERIFIED_TERMINAL_PREFIX + digest(event.event_id),
                                {"event_id": event.event_id, "client_order_id": coid},
                                now,
                            )
                reconciled.append(coid)
        unconfirmed = self._pending_terminals()
        for events in unconfirmed.values():
            reasons.extend(f"terminal_unconfirmed:{event.event_id}" for event, _ in events)
        reasons.extend(
            self._reconcile_settlements(now, deferred=bool(fill_reasons or gaps or unconfirmed))
        )
        projection = ledger.projection()
        pre_reasons = self._reconcile_positions(projection.portfolio)
        pre_reasons += self._reconcile_balance(projection.portfolio, now)
        paper_settlements = self._pending_paper_settlements()
        for settlement in paper_settlements:
            if any(
                s.active and s.order.ticker == settlement.ticker for s in projection.orders.values()
            ):
                reasons.append(f"settlement_orders_active:{settlement.ticker}")
            if settlement.effective_at > now:
                reasons.append(f"settlement_not_effective:{settlement.settlement_id}")
        if paper_settlements and not reasons:
            reasons.extend(
                self._verify_paper_settlements(paper_settlements, projection, pre_reasons, now)
            )
        else:
            reasons.extend(pre_reasons)
        reasons.extend(
            f"settlement_pending:{s.settlement_id}" for s in self._pending_paper_settlements()
        )
        self.unknown_reasons = tuple(sorted(set(reasons)))
        self.needs_reconcile = bool(self.unknown_reasons) or bool(
            ledger.projection().unknown_flags()
        )
        return ReconcileReport(tuple(reconciled), self.unknown_reasons)

    def _verify_paper_settlements(self, settlements, projection, pre_reasons, now):
        """Require the independent venue's post-state before and after ledger settlement."""
        # PaperExchange is the local deterministic simulator, whose venue is expressly
        # ledger-derived; it cannot provide independent evidence of settlement.
        from .simulator import PaperExchange

        synthetic = type(self.gateway) is PaperExchange
        unavailable = [
            reason
            for reason in pre_reasons
            if reason != "balance_mismatch" and not reason.startswith("position_mismatch:")
        ]
        if unavailable or (synthetic and pre_reasons):
            return pre_reasons
        unapplied = [
            s
            for s in settlements
            if self.ledger.settlement(s.settlement_id) is None and self._paper_alias(s) is None
        ]
        try:
            prospective = replay(
                self.ledger.fills(),
                [*self.ledger.settlements(), *unapplied],
                self.ledger.cash_events(),
                list(projection.orders.values()),
            )
        except (PortfolioError, ValueError):
            return ["settlement_conflict"]
        if not synthetic:
            expected_reasons = self._reconcile_positions(prospective)
            expected_reasons += self._reconcile_balance(prospective, now)
            if expected_reasons:
                return ["settlement_post_state_unconfirmed", *expected_reasons]
        try:
            with self.ledger.transaction("paper_settlement_confirmation"):
                for settlement in unapplied:
                    self.ledger.append_settlement(settlement)
        except LedgerConflict:
            return ["settlement_conflict"]
        current = self.ledger.projection().portfolio
        post_reasons = self._reconcile_positions(current)
        post_reasons += self._reconcile_balance(current, now)
        if post_reasons:
            return ["settlement_post_state_unconfirmed", *post_reasons]
        with self.ledger.transaction("paper_settlement_verified"):
            for settlement in settlements:
                key = VERIFIED_SETTLEMENT_PREFIX + digest(settlement.settlement_id)
                if self.ledger.processed(key) is None:
                    self.ledger.mark_processed(
                        key,
                        {
                            "settlement_id": settlement.settlement_id,
                            "verification": "simulated_mirror" if synthetic else "venue_post_state",
                        },
                        now,
                    )
        return []

    def _record_reconciled(self, coid, now, payload, exchange_order_id, unresolved):
        with self.ledger.transaction("reconcile"):
            if unresolved:
                self.ledger.append_event(self._unknown(coid, now))
            self.ledger.append_event(
                OrderEvent(
                    "reconciled:" + digest({"order": coid, "at": now, **payload}),
                    coid,
                    "reconciled",
                    self.source,
                    now,
                    exchange_order_id=exchange_order_id,
                    payload=payload,
                )
            )

    def _record_fill_obligation(self, coid, quantity, now):
        """Persist each distinct reported cumulative count without rewriting ledger history."""
        data = {"client_order_id": coid, "filled_quantity": text(quantity)}
        key = FILL_OBLIGATION_PREFIX + digest(data)
        if self.ledger.processed(key) is None:
            self.ledger.mark_processed(key, data, now)

    def _fill_gaps(self, projection):
        """Unfulfilled v1 obligations and counts in historical reconciliation events."""
        reported = {}
        for coid in projection.orders:
            value = self._venue_filled(coid)
            if value is None:
                reported[coid] = None
            elif value > ZERO:
                reported[coid] = value
        for key, record in self.ledger.processed_inputs().items():
            if key.startswith(FILL_OBLIGATION_PREFIX):
                data = record["data"]
                coid, value = data["client_order_id"], dec(data["filled_quantity"])
                if coid not in projection.orders:
                    raise LedgerError("fill obligation references an unknown order")
                if reported.get(coid, ZERO) is not None:
                    reported[coid] = max(reported.get(coid, ZERO), value)
        return {
            coid: value
            for coid, value in reported.items()
            if value is None or projection.orders[coid].filled_quantity < value
        }

    def _absent_since(self, client_order_id):
        """Receipt time of an order's first `absent` reconciliation, else None."""
        return min(
            (
                e.received_at
                for e in self.ledger.events(client_order_id)
                if e.kind == "reconciled" and e.payload.get("status") == ABSENT
            ),
            default=None,
        )

    def _sweep_open_orders(self, projection):
        """(client ids the venue lists as open, reasons); (None, reasons) when the list
        cannot be read. Each venue-open order must be an active ledger order: one unknown
        to the ledger, or terminal there (e.g. `not_found`, then surfaced), is
        `venue_open_untracked:<client id, else exchange id>`."""
        try:
            listed = list(self.gateway.open_orders())
        except Exception:
            return None, ["open_orders_unavailable"]
        reasons = []
        for item in listed:
            state = projection.orders.get(item.client_order_id)
            if state is None or not state.active:
                name = item.client_order_id or item.exchange_order_id or "unidentified"
                reasons.append(f"venue_open_untracked:{name}")
        return {item.client_order_id for item in listed}, reasons

    @staticmethod
    def _unknown(coid, now):
        return OrderEvent(
            f"{coid}:submit_unknown",
            coid,
            "submit_unknown",
            "local",
            now,
            payload={"reason": "no_submit_outcome_recorded"},
        )

    def _reconcile_fills(self, *, replay=False):
        cursor_data = self.ledger.processed(FILLS_CURSOR)
        cursor = None if replay else (cursor_data.get("cursor") if cursor_data else None)
        seen = {cursor}
        for _ in range(MAX_FILL_PAGES):
            try:
                fills, next_cursor = self.gateway.fills_since(cursor)
            except Exception:
                return ["fills_unavailable"], cursor
            for fill in fills:
                try:
                    self.ledger.append_fill(fill)
                except LedgerConflict:
                    return [f"fill_conflict:{fill.fill_id}"], cursor
            if next_cursor == cursor:
                return [], cursor
            if next_cursor in seen:
                return ["fills_cursor_cycle"], cursor
            seen.add(next_cursor)
            cursor = next_cursor
        return ["fills_pagination_exceeded"], cursor

    @in_exact
    def _overlap_reason(self, item, pending):
        """Reject an overlap unless every comparable field and payout agrees."""
        if pending.supersedes_id is not None or (
            pending.ticker,
            pending.result,
            pending.settlement_value,
            pending.source_ref,
            pending.effective_at,
        ) != (item.ticker, item.result, item.settlement_value, item.source_ref, item.settled_at):
            return "settlement_conflict"
        if item.fee != ZERO:
            return "settlement_fee"
        projection = self.ledger.projection()
        states = [s for s in projection.orders.values() if s.order.ticker == item.ticker]
        if any(s.active for s in states):
            return "settlement_orders_active"
        for state in states:
            reported = self._venue_filled(state.order.client_order_id)
            if reported is None or state.filled_quantity < reported:
                return "settlement_fills_missing"
        recorded = projection.portfolio.settlements.get(item.ticker)
        if recorded is not None:
            if not self._same_settlement(pending, recorded):
                return "settlement_conflict"
            prior = self.ledger.settlements()
            if sum(s.ticker == item.ticker for s in prior) != 1:
                return "settlement_conflict"
            try:
                portfolio = replay(
                    self.ledger.fills(),
                    [s for s in prior if s.settlement_id != recorded.settlement_id],
                    self.ledger.cash_events(),
                    list(projection.orders.values()),
                )
            except (PortfolioError, ValueError):
                return "settlement_conflict"
        else:
            portfolio = projection.portfolio
        held = portfolio.holding(item.ticker)
        payout = held.yes_qty * item.settlement_value + held.no_qty * (ONE - item.settlement_value)
        if (item.yes_count, item.no_count, item.revenue) != (held.yes_qty, held.no_qty, payout):
            return "settlement_mismatch"
        return None

    def _settlement_proof_scan(self, read):
        """Bounded origin replay; return no evidence on malformed or partial scans."""
        cursor, seen, records, count = None, {None}, {}, 0
        for _ in range(MAX_SETTLEMENT_PROOF_PAGES):
            try:
                page, next_cursor = read(cursor)
            except Exception:
                return [], cursor, ["settlements_unavailable"]
            if not isinstance(page, (list, tuple)) or not (
                next_cursor is None or isinstance(next_cursor, str)
            ):
                return [], cursor, ["settlements_invalid_page"]
            count += len(page)
            if count > MAX_SETTLEMENT_PROOF_RECORDS:
                return [], cursor, ["settlements_proof_limit"]
            for item in page:
                if isinstance(item, UnreadableSettlement):
                    return [], cursor, [f"settlement_unreadable:{item.token}"]
                if not isinstance(item, VenueSettlement):
                    return [], cursor, ["settlements_invalid_page"]
                previous = records.get(item.ticker)
                if previous is not None and settlement_fingerprint(
                    previous
                ) != settlement_fingerprint(item):
                    return [], cursor, [f"settlement_conflict:{item.ticker}"]
                records[item.ticker] = item
            if next_cursor is None or next_cursor == cursor:
                return list(records.values()), next_cursor, []
            if next_cursor in seen:
                return [], cursor, ["settlements_cursor_cycle"]
            seen.add(next_cursor)
            cursor = next_cursor
        return [], cursor, ["settlements_proof_limit"]

    def _reconcile_settlements(self, now, *, deferred=False):
        """Record the venue's settlements of this ledger's markets.

        Runs only after a clean fills reconciliation with no outstanding fill obligations
        (otherwise `settlements_deferred`).
        A settlement is recorded only when it agrees exactly with the ledger: the market
        has ledger orders, none is still active, the ledger holds at least every fill the
        venue reported for each of them (`reconciled` events), the YES and NO counts it
        settled equal the ledger's holding, the cash it paid equals that holding's payout,
        and it charged no fee (the ledger models none). A market already settled in the
        ledger (by the executor or an operator's correction) only has to agree on result
        and value. Otherwise nothing is recorded, the reason blocks risk-increasing
        orders, and the cursor is kept so the next reconciliation reads the record again;
        an operator either records the settlement through the ledger or acknowledges the
        record (`acknowledge_settlement`) after investigating. Once a market is settled in
        the ledger, later changes to the venue record other than its result or value
        surface only through the positions and balance checks. For a pending paper
        settlement observed on the venue, overlapping identities require exact time,
        source, outcome, holdings, payout and fee agreement; the stored fingerprint then
        fails closed on changed records. An evidenced zero-position overlap is allowed.

        An acknowledgement covers exactly the venue records whose fingerprints it names
        (`acknowledge_settlement`, review N-34a): those are skipped, whether or not the
        ledger has settled the market. Any other record the venue lists for the token
        (new, or the same source time with changed content) is reconciled as if nothing
        had been acknowledged: a readable one through the rules above, so for a market
        the ledger has settled it must agree on result and value or `settlement_conflict`
        is reported until an immutable operator correction supersedes that settlement;
        an unparseable one as `settlement_unreadable`. A legacy acknowledgement that
        names no evidence covers nothing (its record is reported again and a warning is
        logged) until the operator re-acknowledges with evidence.

        A fill arriving after its market's settlement was recorded contradicts the venue's
        own final fill count for its order or the counts it settled, and stays refused by
        the ledger.
        """
        pending = {s.ticker: s for s in self._pending_paper_settlements()}
        aliases = {
            record["data"]["venue"]["ticker"]: record["data"]
            for key, record in self.ledger.processed_inputs().items()
            if key.startswith(SETTLEMENT_OVERLAP_PREFIX)
        }
        read = getattr(self.gateway, "settlements_since", None)
        if read is None:
            if not pending and not aliases:
                return []
            from .simulator import PaperExchange

            return (
                []
                if type(self.gateway) is PaperExchange and not aliases
                else ["settlement_listing_unavailable"]
            )
        if deferred:
            return ["settlements_deferred"]
        data = self.ledger.processed(SETTLEMENTS_CURSOR)
        saved_cursor = data.get("cursor") if data else None
        if pending or aliases:
            venue, next_cursor, scan_reasons = self._settlement_proof_scan(read)
            if scan_reasons:
                return scan_reasons
            by_ticker = {item.ticker: item for item in venue}
            reasons = []
            for ticker in sorted(set(pending) | set(aliases)):
                item = by_ticker.get(ticker)
                if item is None:
                    reasons.append(f"settlement_evidence_missing:{ticker}")
                elif (
                    ticker in aliases
                    and settlement_fingerprint(item) != aliases[ticker]["fingerprint"]
                ):
                    reasons.append(f"settlement_conflict:{ticker}")
            if reasons:
                return reasons
        else:
            try:
                venue, next_cursor = read(saved_cursor)
            except Exception:
                return ["settlements_unavailable"]
        reasons = []
        scoped, legacy = self._acknowledgements()
        for item in venue:
            unreadable = isinstance(item, UnreadableSettlement)
            token = item.token if unreadable else item.ticker
            covered = scoped.get(token)
            alias_key = SETTLEMENT_OVERLAP_PREFIX + digest(token)
            alias = self.ledger.processed(alias_key)
            current = self.ledger.projection().portfolio.settlements.get(token)
            if alias and (
                unreadable
                or settlement_fingerprint(item) != alias["fingerprint"]
                or current is None
                or current.settlement_id != alias["canonical_id"]
            ):
                reason = "settlement_conflict"
            elif token in pending:
                reason = (
                    "settlement_unreadable"
                    if unreadable
                    else self._overlap_reason(item, pending[token])
                )
                if reason is None and covered and settlement_fingerprint(item) in covered:
                    reason = "settlement_conflict"
                if reason is None:
                    try:
                        with self.ledger.transaction("paper_venue_overlap"):
                            reason = self._settle(item, allow_empty=True)
                            if reason is None:
                                current = self.ledger.projection().portfolio.settlements[token]
                                data = {
                                    "pending_id": pending[token].settlement_id,
                                    "canonical_id": current.settlement_id,
                                    "fingerprint": settlement_fingerprint(item),
                                    "venue": {"ticker": item.ticker, **_settlement_summary(item)},
                                }
                                if alias is not None and alias != data:
                                    raise LedgerConflict("venue settlement overlap changed")
                                if alias is None:
                                    self.ledger.mark_processed(alias_key, data, now)
                    except LedgerConflict:
                        reason = "settlement_conflict"
            elif covered:
                reason = self._acknowledged(item, unreadable, covered)
            else:
                reason = "settlement_unreadable" if unreadable else self._settle(item)
            if reason is not None:
                if token in legacy:
                    log.warning(
                        "acknowledgement of %s names no evidence and does not cover %s",
                        token,
                        reason,
                    )
                reasons.append(f"{reason}:{token}")
        if not reasons and next_cursor != saved_cursor:
            self.ledger.set_checkpoint(SETTLEMENTS_CURSOR, {"cursor": next_cursor}, now)
        return reasons

    def _acknowledgements(self):
        """Evidence-scoped acknowledgements by token (`{token: {fingerprint, ...}}`) and
        the tokens of legacy acknowledgements that name no evidence."""
        scoped, legacy = {}, set()
        for key, record in self.ledger.processed_inputs().items():
            if not key.startswith(SETTLEMENT_ACK_PREFIX):
                continue
            data = record.get("data") if isinstance(record, dict) else None
            token = data.get("token") if isinstance(data, dict) else None
            evidence = data.get("evidence") if isinstance(data, dict) else None
            if isinstance(token, str) and isinstance(evidence, list) and evidence:
                scoped.setdefault(token, set()).update(
                    v for v in evidence if isinstance(v, str) and FINGERPRINT.fullmatch(v)
                )
            else:
                legacy.add(key[len(SETTLEMENT_ACK_PREFIX) :])
        return scoped, legacy

    def _acknowledged(self, item, unreadable, covered):
        """Reason for a venue record of a token with acknowledged evidence `covered`, or
        None to skip it. "Covered" means the operator resolved that record outside the
        executor: it is never recorded and never hidden from the ledger's settlement.

        A lone readable record whose fingerprint is not covered is reconciled as usual
        (`_settle`). A covered one is skipped, unless the ledger has settled the market
        and the record disagrees on result or value: then the ledger's settlement is
        supported by nothing the venue lists (`settlement_conflict`).

        A group (`UnreadableSettlement`) never records anything. It is skipped only when
        every record behind it is covered and, if the ledger has settled the market, at
        least one of its parsed records agrees with that settlement. An uncovered parsed
        record that disagrees with the ledger's settlement is `settlement_conflict`; any
        other uncovered record, parsed or not, is `settlement_unreadable` until the
        operator acknowledges it on its own evidence. An old acknowledged record never
        covers, and never records, a newly observed one."""
        ticker = item.token if unreadable else item.ticker
        recorded = self.ledger.projection().portfolio.settlements.get(ticker)
        current = None if recorded is None else (recorded.result, recorded.settlement_value)

        def agrees(record):
            return (record.result, record.settlement_value) == current

        if not unreadable:
            if settlement_fingerprint(item) not in covered:
                return self._settle(item)
            return "settlement_conflict" if current is not None and not agrees(item) else None
        if not item.fingerprints:
            return "settlement_unreadable"
        parsed = {settlement_fingerprint(r): r for r in item.records}
        remaining = [r for fp, r in parsed.items() if fp not in covered]
        unparsed = [fp for fp in item.fingerprints if fp not in covered and fp not in parsed]
        if current is not None:
            if any(not agrees(r) for r in remaining):
                return "settlement_conflict"
            if parsed and not any(agrees(r) for r in parsed.values()):
                return "settlement_conflict"
        if remaining or unparsed:
            return "settlement_unreadable"
        return None

    def _venue_filled(self, client_order_id):
        """The largest fill count the venue reported for an order in `reconciled` events
        (zero when there are none); None when such an event lacks it."""
        reported = ZERO
        for event in self.ledger.events(client_order_id):
            if event.kind == "reconciled":
                value = event.payload.get("filled_quantity")
                if value is None:
                    return None
                reported = max(reported, dec(value, "filled_quantity"))
        return reported

    @in_exact
    def _settle(self, item, *, allow_empty=False):
        projection = self.ledger.projection()
        recorded = projection.portfolio.settlements.get(item.ticker)
        if recorded is not None:
            agrees = (recorded.result, recorded.settlement_value) == (
                item.result,
                item.settlement_value,
            )
            return None if agrees else "settlement_conflict"
        states = [s for s in projection.orders.values() if s.order.ticker == item.ticker]
        if not states and not allow_empty:
            return "settlement_foreign"
        if any(s.active for s in states):
            return "settlement_orders_active"
        for state in states:
            # Canceled at the venue (e.g. at close) is terminal before its fills arrive.
            reported = self._venue_filled(state.order.client_order_id)
            if reported is None or state.filled_quantity < reported:
                return "settlement_fills_missing"
        if item.fee != ZERO:
            return "settlement_fee"
        held = projection.portfolio.holding(item.ticker)
        value = item.settlement_value
        payout = held.yes_qty * value + held.no_qty * (ONE - value)
        if (item.yes_count, item.no_count, item.revenue) != (held.yes_qty, held.no_qty, payout):
            return "settlement_mismatch"
        settlement = Settlement(
            # A venue settles each market of an account once.
            settlement_id="kalshi:" + item.ticker,
            ticker=item.ticker,
            result=item.result,
            settlement_value=item.settlement_value,
            source_ref=item.source_ref,
            effective_at=item.settled_at,
        )
        try:
            self.ledger.append_settlement(settlement)
        except LedgerConflict:
            return "settlement_conflict"
        return None

    def _reconcile_positions(self, portfolio):
        try:
            venue = self.gateway.positions()
        except Exception:
            return ["positions_unavailable"]
        out = []
        for ticker in sorted(set(venue) | set(portfolio.holdings)):
            theirs = venue.get(ticker)
            ours = portfolio.holding(ticker)
            quantities = (theirs.yes_qty, theirs.no_qty) if theirs is not None else (ZERO, ZERO)
            if quantities != (ours.yes_qty, ours.no_qty):
                out.append(f"position_mismatch:{ticker}")
        return out

    def _reconcile_balance(self, portfolio, now):
        try:
            balance = self.gateway.balance()
        except Exception:
            return ["balance_unavailable"]
        if balance is None:
            return ["balance_unknown"]
        balance = dec(balance, "balance")
        if self.ledger.environment == "live":
            event_id = "balance:" + digest({"amount": balance, "at": now})
            self.ledger.append_cash_event(CashEvent(event_id, "balance_observed", balance, now))
        return [] if balance == portfolio.cash else ["balance_mismatch"]
