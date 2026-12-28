"""Port of src/lib/collections/case.ts (early, for invoicing.api.16): a collection case as the ledger stores it
(collection_cases), the view the invoice page renders, and the one function that writes what the provider says about a case
(apply_case_snapshot): the open-case service, the actions, the on-demand refresh and the sync cron all go through it, so a
snapshot reads the same whoever fetched it.

A row is a mapping with the table's columns, a snapshot the contract's camelCase CollectionsCase, a view a mapping with the
TypeScript's keys.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NotRequired, TypedDict

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.uuid import is_uuid
from api.common.js_error import js_slice
from api.common.observability.redact import iso_string
from api.events.bus import event_bus
from api.events.types import CollectionCaseClosed, CollectionCaseUpdated, event
from api.invoices.collections_collected_payment_record import record_collected_payments
from api.invoices.collections_personal_number import strip_personal_numbers, strip_personal_numbers_deep
from api.invoices.collections_rows import Row, failure_text, insert_once, read_row, read_rows, table_of, update_rows
from api.models.platform import CollectionCase, CollectionCaseEvent, CollectionPaymentForward
from api.money import round_ore

log = structlog.get_logger("collections/case")

_CASES = table_of(CollectionCase)
_FORWARDS = table_of(CollectionPaymentForward)


async def load_open_case_for_invoice(session: AsyncSession, company_id: Any, invoice_id: str) -> Row | None:
  """The invoice's open case (any submission status), or None."""
  return await read_row(
    session,
    "SELECT * FROM collection_cases WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND is_open",
    c=str(company_id),
    i=invoice_id,
  )


async def load_current_case_for_invoice(session: AsyncSession, company_id: Any, invoice_id: str) -> Row | None:
  """The invoice's open case, else its most recent one (a closed or refused case keeps its card)."""
  return await read_row(
    session,
    """SELECT * FROM collection_cases WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND submission_status <> 'preparing'
       ORDER BY is_open DESC, created_at DESC LIMIT 1""",
    c=str(company_id),
    i=invoice_id,
  )


async def load_case_by_id(session: AsyncSession, company_id: Any | None, case_id: str) -> Row | None:
  return await read_row(
    session,
    "SELECT * FROM collection_cases WHERE id = CAST(:i AS uuid) AND (CAST(:c AS uuid) IS NULL OR company_id = CAST(:c AS uuid))",
    i=case_id,
    c=str(company_id) if company_id else None,
  )


# ── Events ───────────────────────────────────────────────────────────────────────────────────────────────────────


class NewCaseEvent(TypedDict):
  kind: str
  label: str
  occurredAt: str
  stageFrom: NotRequired[str | None]
  stageTo: NotRequired[str | None]
  direction: NotRequired[str | None]
  amount: NotRequired[Any]
  actorUserId: NotRequired[Any]
  providerEventRef: NotRequired[str | None]
  raw: NotRequired[dict[str, Any] | None]


_MAX_LABEL = 500


async def _recorded_event_refs(session: AsyncSession, case_id: str) -> set[str]:
  rows = await read_rows(
    session, "SELECT provider_event_ref FROM collection_case_events WHERE case_id = CAST(:i AS uuid) AND provider_event_ref IS NOT NULL", i=case_id
  )
  return {r["provider_event_ref"] for r in rows}


async def append_case_events(session: AsyncSession, row: Mapping[str, Any], events: Sequence[NewCaseEvent]) -> None:
  """Append trail rows; a provider event already recorded for the case is skipped. A re-read brings the provider's whole timeline
  again, so the events the trail holds are looked up first and only the new ones are written; the conflict target still drops one
  a concurrent reader wrote in between, and the ledger's own rows (no provider ref) always land. Provider events go first."""
  known = await _recorded_event_refs(session, row["id"]) if any(e.get("providerEventRef") is not None for e in events) else set()
  for e in sorted(events, key=lambda e: e.get("providerEventRef") is None):
    ref = e.get("providerEventRef")
    if ref is not None and ref in known:
      continue
    amount = e.get("amount")
    raw = e.get("raw")
    await insert_once(
      session,
      CollectionCaseEvent,
      {
        "company_id": row["company_id"],
        "case_id": row["id"],
        "occurred_at": e["occurredAt"],
        "kind": e["kind"],
        "stage_from": e.get("stageFrom"),
        "stage_to": e.get("stageTo"),
        "direction": e.get("direction"),
        "label": js_slice(strip_personal_numbers(e["label"]), _MAX_LABEL) or e["kind"],
        "amount": None if amount is None else round_ore(amount),
        "actor_user_id": e.get("actorUserId"),
        "provider_event_ref": ref,
        "raw": strip_personal_numbers_deep(raw) if raw else None,
      },
      ["case_id", "provider_event_ref"],
    )


async def load_case_events(session: AsyncSession, case_id: Any, limit: int = 200) -> list[Row]:
  """The case's trail, newest first."""
  return await read_rows(
    session,
    """SELECT id, case_id, occurred_at, kind, stage_from, stage_to, direction, label, amount, actor_user_id, provider_event_ref
       FROM collection_case_events WHERE case_id = CAST(:i AS uuid) ORDER BY occurred_at DESC LIMIT :n""",
    i=str(case_id),
    n=limit,
  )


async def count_user_actions(session: AsyncSession, case_id: str) -> int:
  """How many decisions the company has taken on the case: the idempotency key of the next action counts them."""
  row = await read_row(session, "SELECT count(*) AS n FROM collection_case_events WHERE case_id = CAST(:i AS uuid) AND kind = 'user_action'", i=case_id)
  return int(row["n"]) if row else 0


# ── Snapshots ────────────────────────────────────────────────────────────────────────────────────────────────────


def snapshot_case_patch(row: Mapping[str, Any], snapshot: Mapping[str, Any], now: datetime) -> dict[str, Any]:
  """The columns a provider snapshot sets on the case."""
  at = iso_string(now)
  is_open = snapshot["isOpen"]
  closing = row["is_open"] and not is_open
  reopening = not row["is_open"] and is_open
  return {
    "submission_status": "registered",
    "submission_request": None,
    "provider_case_ref": row["provider_case_ref"] if row["provider_case_ref"] is not None else snapshot["caseRef"],
    "provider_case_number": snapshot["caseNumber"],
    "parent_case_ref": snapshot["parentCaseRef"],
    "stage": snapshot["stage"],
    "decision_kind": snapshot["decisionKind"] if snapshot["stage"] == "awaiting_decision" else None,
    "is_open": is_open,
    "close_reason": None if is_open else snapshot["closeReason"],
    "closed_at": at if closing else None if reopening else row["closed_at"],
    "provider_state": snapshot["providerState"],
    "provider_state_label": js_slice(strip_personal_numbers(snapshot["providerStateLabel"]), _MAX_LABEL),
    "next_action_date": snapshot["nextActionDate"],
    "next_action_label": js_slice(strip_personal_numbers(snapshot["nextActionLabel"]), _MAX_LABEL) if snapshot["nextActionLabel"] else None,
    "actions": list(snapshot["actions"]) if is_open else [],
    "outstanding_principal": round_ore(snapshot["outstandingPrincipal"]),
    "outstanding_total": round_ore(snapshot["outstandingTotal"]),
    "last_synced_at": at,
    "sync_error": None,
    # A closed case holds nothing to pause or reconcile.
    **({} if is_open else {"paused_by_sweep": False, "pause_reason": None, "outstanding_mismatch": None}),
  }


# Ledger-written trail rows carry a reference with one of these prefixes; their label is a key the case card translates.
COLLECTED_EVENT_PREFIX = "collected:"
RECONCILE_EVENT_PREFIX = "reconcile:"


def snapshot_events(snapshot: Mapping[str, Any]) -> list[NewCaseEvent]:
  """The provider's timeline as trail rows, and the payments the customer made to the provider itself, read out once each: what
  the provider says it collected (its own payment list, never the payments the ledger reported). Booking them is a separate
  step."""
  events: list[NewCaseEvent] = [
    {
      "kind": e["kind"],
      "label": e["label"] or e["kind"],
      "occurredAt": e["occurredAt"],
      "direction": e["direction"],
      "amount": e["amount"],
      "providerEventRef": e["eventRef"],
    }
    for e in snapshot["events"]
  ]
  for p in snapshot["collectedPayments"]:
    if not p["paymentRef"] or not (round_ore(p["total"]) > 0 or round_ore(p["capitalPaid"]) > 0):
      continue
    events.append(
      {
        "kind": "payment",
        "label": "collected",
        "occurredAt": f"{p['paidAt']}T12:00:00.000Z",
        "direction": "from_debtor",
        "amount": round_ore(p["total"] if p["total"] > 0 else p["capitalPaid"]),
        "providerEventRef": js_slice(f"{COLLECTED_EVENT_PREFIX}{p['paymentRef']}", 128),
        "raw": {
          "capital_paid": round_ore(p["capitalPaid"]),
          "to_creditor_other": round_ore(p["toCreditorOther"]),
          "to_agency": round_ore(p["toAgency"]),
        },
      }
    )
  return events


# Provider event kinds that mark a move to a new stage.
_TRANSITION_EVENT_KINDS = frozenset({"stage", "letter", "decision"})


async def _transition_marker(session: AsyncSession, case_id: str, events: list[NewCaseEvent]) -> NewCaseEvent | None:
  """The newest provider event this read brings for the first time that marks a stage move, or None. Events already recorded for
  the case marked an earlier move."""
  candidates = [e for e in events if e.get("providerEventRef") and e["kind"] in _TRANSITION_EVENT_KINDS]
  if not candidates:
    return None
  seen = await _recorded_event_refs(session, case_id)
  newest: NewCaseEvent | None = None
  for e in candidates:
    if e["providerEventRef"] not in seen and (newest is None or e["occurredAt"] >= newest["occurredAt"]):
      newest = e
  return newest


@dataclass(frozen=True, slots=True)
class ApplySnapshotResult:
  row: Row
  stage_changed: bool
  closed: bool


async def apply_case_snapshot(
  session: AsyncSession, row: Mapping[str, Any], snapshot: Mapping[str, Any], *, now: datetime | None = None, user_id: Any = None
) -> ApplySnapshotResult:
  """Store what the provider says about a case: the stage, the decision it waits for, the actions it offers, the amounts, its
  timeline. The stage transition is a conditional update on the stage the caller read, so two concurrent readers record one stage
  event, not two."""
  now = now or datetime.now(UTC)
  patch = snapshot_case_patch(row, snapshot, now)
  this_case = _CASES.c.id == row["id"]
  written = await update_rows(session, CollectionCase, patch, this_case, _CASES.c.stage == row["stage"], _CASES.c.is_open.is_(row["is_open"]))
  won = bool(written)
  if not won:
    # Someone else moved the case first: write the same snapshot without the transition.
    written = await update_rows(session, CollectionCase, patch, this_case)
    if not written:
      raise RuntimeError(f"collection case {row['id']} disappeared")
  updated = written[0]

  stage_changed = won and (row["stage"] != updated["stage"] or row["is_open"] != updated["is_open"])
  closed = won and row["is_open"] and not updated["is_open"]
  events = snapshot_events(snapshot)
  if stage_changed:
    # A letter, a stage or a decision the provider reports with this read marks the transition; a row of our own only when it
    # reported none, so a letter never shows twice.
    marker = await _transition_marker(session, updated["id"], events)
    if marker is not None:
      marker["stageFrom"], marker["stageTo"] = row["stage"], updated["stage"]
    else:
      events.append(
        {
          "kind": "stage",
          "label": updated["provider_state_label"] or updated["stage"],
          "occurredAt": iso_string(now),
          "direction": "internal",
          "stageFrom": row["stage"],
          "stageTo": updated["stage"],
        }
      )
  await append_case_events(session, updated, events)
  await acknowledge_reported_payments(session, updated, snapshot, now)
  # What the customer paid the provider itself, kept for its booking. Best-effort: the next read records it again.
  try:
    async with session.begin_nested():
      await record_collected_payments(session, updated, snapshot)
  except Exception as error:
    log.warning("collected payments not recorded", caseId=updated["id"], error=failure_text(error))

  # The person who acted, else (a change the sync read) the person who handed the invoice over.
  event_user_id = user_id or updated["opened_by"]
  if stage_changed and event_user_id:
    payload = CollectionCaseClosed if closed else CollectionCaseUpdated
    try:
      await event_bus.emit(
        event(
          payload(
            case_id=updated["id"],
            invoice_id=updated["invoice_id"],
            stage=updated["stage"],
            previous_stage=row["stage"],
            close_reason=updated["close_reason"],
            company_id=updated["company_id"],
            user_id=str(event_user_id),
          )
        ),
        session=session,
      )
    except Exception as error:
      log.warning("collection case event emit failed", caseId=updated["id"], error=failure_text(error))
  return ApplySnapshotResult(row=updated, stage_changed=stage_changed, closed=closed)


async def acknowledge_reported_payments(session: AsyncSession, case_row: Mapping[str, Any], snapshot: Mapping[str, Any], now: datetime) -> None:
  """Mark the payment reports the provider lists as its own as acknowledged on their forward rows. Best-effort: the next read
  repeats it."""
  refs = list(dict.fromkeys(p["paymentRef"] for p in snapshot["reportedPayments"] if is_uuid(p["paymentRef"])))
  if not refs:
    return
  c = _FORWARDS.c
  try:
    async with session.begin_nested():
      await update_rows(
        session,
        CollectionPaymentForward,
        {"acknowledged_at": iso_string(now)},
        c.case_id == case_row["id"],
        c.kind == "payment",
        c.invoice_payment_id.in_(refs),
        c.status.in_(["forwarded", "revert_pending"]),
        c.acknowledged_at.is_(None),
      )
  except Exception as error:
    log.warning("collection forwards not acknowledged", caseId=case_row["id"], error=failure_text(error))


async def record_case_sync_error(session: AsyncSession, row: Mapping[str, Any], code: str) -> None:
  """Record that reading or retrying a case failed, without touching what the provider last said."""
  try:
    async with session.begin_nested():
      await update_rows(session, CollectionCase, {"sync_error": js_slice(code, 200)}, _CASES.c.id == row["id"])
  except Exception as error:
    log.warning("collection_cases sync_error update failed", caseId=row["id"], error=failure_text(error))


# ── The view ─────────────────────────────────────────────────────────────────────────────────────────────────────


def event_label_key(row: Mapping[str, Any]) -> str | None:
  """The message key of a ledger-written trail row, or None for the provider's own rows (shown as written)."""
  ref = row["provider_event_ref"] or ""
  kind, label = row["kind"], row["label"]
  if kind == "user_action":
    return f"event_action_{label}"
  if kind in ("payment_forwarded", "payment_reverted", "credit_forwarded"):
    return f"event_forward_{kind}_{label}"
  if kind == "possible_payment":
    return f"event_possible_payment_{label}"
  if ref.startswith(COLLECTED_EVENT_PREFIX):
    return "event_collected"
  if ref.startswith(RECONCILE_EVENT_PREFIX):
    return f"event_reconcile_{label}"
  return None


_PAUSE_REASONS = frozenset({"possible_payment", "outstanding_mismatch"})


def case_view(
  row: Mapping[str, Any],
  events: Sequence[Mapping[str, Any]],
  forward_issues: Sequence[Mapping[str, Any]] = (),
  possible_payments: Sequence[Mapping[str, Any]] = (),
  *,
  forwards_in_flight: bool = False,
) -> dict[str, Any]:
  """The case as the invoice page renders it: never the provider's handle or the in-flight request."""
  mismatch, expected = row["outstanding_mismatch"], row["outstanding_expected"]
  is_open = row["is_open"]
  return {
    "id": row["id"],
    "invoiceId": row["invoice_id"],
    "origin": row["origin"],
    "startStep": row["start_step"],
    "submissionStatus": row["submission_status"],
    "caseNumber": row["provider_case_number"],
    "merged": row["parent_case_ref"] is not None,
    "stage": row["stage"],
    "decisionKind": row["decision_kind"],
    "isOpen": is_open,
    "closeReason": row["close_reason"],
    "providerStateLabel": row["provider_state_label"],
    "nextActionDate": row["next_action_date"],
    "nextActionLabel": row["next_action_label"],
    "actions": row["actions"] if is_open and row["submission_status"] == "registered" else [],
    "claimAmount": row["claim_amount"],
    "outstandingPrincipal": row["outstanding_principal"],
    "outstandingTotal": row["outstanding_total"],
    "pausedBySweep": row["paused_by_sweep"],
    # Why the ledger paused the case on its own.
    "pauseReason": row["pause_reason"] if row["paused_by_sweep"] and row["pause_reason"] in _PAUSE_REASONS else None,
    # The provider claims a different principal than the books expect; None while they agree.
    "outstandingMismatch": {"provider": round_ore(expected + mismatch), "expected": expected}
    if is_open and mismatch is not None and expected is not None
    else None,
    # Bank rows the sweep found that may pay the invoice, still unanswered.
    "possiblePayments": list(possible_payments) if is_open else [],
    "openedAt": row["opened_at"],
    "closedAt": row["closed_at"],
    "lastSyncedAt": row["last_synced_at"],
    "syncError": row["sync_error"],
    "forwardIssues": list(forward_issues),
    # A report is on its way to the provider: the amounts shown predate it, and the page reads the case again shortly.
    "forwardsInFlight": forwards_in_flight,
    "events": _with_handover_event(
      row,
      [
        {
          "id": e["id"],
          "occurredAt": e["occurred_at"],
          "kind": e["kind"],
          "stageFrom": e["stage_from"],
          "stageTo": e["stage_to"],
          "direction": e["direction"],
          "label": e["label"],
          "labelKey": event_label_key(e),
          "amount": e["amount"],
        }
        for e in events
      ],
    ),
  }


def _with_handover_event(row: Mapping[str, Any], events: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The handover itself on the trail, newest first like the rest: the case row records when the company sent the invoice and
  where it starts, no event row does. Shown once the provider registered the claim."""
  if not row["opened_at"] or row["submission_status"] != "registered":
    return events
  label = f"handover_{row['start_step']}"
  handover = {
    "id": f"handover:{row['id']}",
    "occurredAt": row["opened_at"],
    "kind": "user_action",
    "stageFrom": None,
    "stageTo": None,
    "direction": "internal",
    "label": label,
    "labelKey": f"event_action_{label}",
    "amount": row["claim_amount"],
  }
  at = next((i for i, e in enumerate(events) if e["occurredAt"] < handover["occurredAt"]), len(events))
  return [*events[:at], handover, *events[at:]]
