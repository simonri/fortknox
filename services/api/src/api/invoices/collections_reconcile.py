"""Port of src/lib/collections/reconcile.ts: the reconcile of cases under collection, the guarantee behind the forwarding triggers and
the drain.

Every sync run, reconcile_collection_forwards (collection_reconcile.py) makes sure every payment and credit note on a case invoice has
its forward row and that a removed payment is reverted, before the drain sends them.

Once a day (and every run for a case already flagged), each open case is read from the provider and compared with the books:

  - A payment the drain reported that the provider does not list as received within a day is sent once more, under the same key and with
    the same body (Connect answers a repeat with the first result).
  - The provider's remaining principal must equal what the books expect: the customer's share still owed, plus reports not sent yet,
    less removed payments the provider still holds and payments the provider collected itself that are not booked yet. A difference
    raises an Att göra row ("Beloppet hos {provider} stämmer inte med fakturan") until the two agree. A provider that claims MORE than
    the books (a write-off or an adjustment with no payment row, which nothing reports) also has the case paused: it would dun the
    customer for money that is not owed. One that claims less is only flagged: the customer is not harmed.

Obligation work: it runs whatever the start gates say. What a case recorded is committed before the next provider call, on the caller's
session: the session is the reconcile's own.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.observability.redact import iso_string
from api.invoices.collection_reconcile import ForwardReconcileSummary as ForwardReconcileSummary
from api.invoices.collection_reconcile import reconcile_collection_forwards as reconcile_collection_forwards
from api.invoices.collections_bank_sweep import SweepDeps, pause_case_automatically
from api.invoices.collections_case import RECONCILE_EVENT_PREFIX, append_case_events, apply_case_snapshot, record_case_sync_error
from api.invoices.collections_case_actions import load_ledger_remaining
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_port import CollectionsAdapter, CollectionsCallContext
from api.invoices.collections_readiness import HandoverNotFoundError
from api.invoices.collections_rows import Row, failure_text, read_rows, table_of, update_rows
from api.invoices.collections_service_deps import adapter_for_connection, call_context, land, load_connection_by_id
from api.logging import Logger
from api.models.platform import CollectionCase, CollectionPaymentForward
from api.money import round_ore

_default_log = structlog.get_logger("collections/reconcile")

_CASES = table_of(CollectionCase)
_FORWARDS = table_of(CollectionPaymentForward)
_ZERO = Decimal(0)

UNACKNOWLEDGED_RESEND_MS = 24 * 3_600_000
"""A payment report not listed by the provider this long after it was sent is sent once more."""
FORWARD_SETTLE_MS = 2 * 60_000
"""A forward finished this recently may not show in the snapshot yet: the comparison waits for the next run."""


class ReconcileDeps(SweepDeps):
  """What the sweep runs with: the session, the clock, the adapters and the budget."""

  def logger(self) -> Logger:
    return self.log or _default_log


def expected_provider_principal(*, ledger_remaining: Decimal, forwards: Iterable[Mapping[str, Any]], collected_unbooked: Decimal) -> Decimal:
  """What the books expect the provider's remaining principal to be. Pure.

  ledger_remaining   the customer's share still owed by the books
  + unsent           payments and credit notes recorded but not reported yet
  - held_removed     removed payments the provider still counts (revert not done)
  - collected        capital the provider collected itself, not booked yet"""
  unsent = held_removed = _ZERO
  for f in forwards:
    if f["status"] == "pending" or (f["status"] == "failed" and f["forwarded_at"] is None):
      unsent += f["amount"] if f["request_amount"] is None else f["request_amount"]
    elif f["status"] in ("revert_pending", "failed"):
      held_removed += f["amount"] if f["sent_amount"] is None else f["sent_amount"]
  return round_ore(max(_ZERO, ledger_remaining + unsent - held_removed - collected_unbooked))


async def _collected_unbooked(session: AsyncSession, row: Mapping[str, Any], snapshot: Mapping[str, Any]) -> Decimal:
  """The provider's collected capital the books have not booked yet (no collections payment row carries its ref)."""
  collected = [p for p in snapshot["collectedPayments"] if round_ore(p["capitalPaid"]) > 0]
  if not collected:
    return _ZERO
  payments = await read_rows(
    session,
    """SELECT external_ref FROM invoice_payments
       WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND source = 'collections' AND external_ref IS NOT NULL""",
    c=row["company_id"],
    i=row["invoice_id"],
  )
  booked = {p["external_ref"] for p in payments}
  return round_ore(sum((round_ore(p["capitalPaid"]) for p in collected if p["paymentRef"] not in booked), _ZERO))


async def reconcile_cases(deps: ReconcileDeps, *, only: Literal["all", "mismatched"], company_id: Any | None = None) -> dict[str, Any]:
  """Reconcile open cases: every one (the daily run) or only those already flagged (every other run, so a fixed difference clears
  quickly). A failing case never stops the rest. Answers {checked, mismatched, paused, resent, failed, complete}, `complete` False when
  the budget ran out before every case was checked."""
  summary: dict[str, Any] = {"checked": 0, "mismatched": 0, "paused": 0, "resent": 0, "failed": 0, "complete": True}
  rows = await read_rows(
    deps.session,
    """SELECT * FROM collection_cases
       WHERE is_open AND submission_status = 'registered' AND (:all OR outstanding_mismatch IS NOT NULL)
         AND (CAST(:c AS uuid) IS NULL OR company_id = CAST(:c AS uuid)) ORDER BY id""",
    all=only == "all",
    c=str(company_id) if company_id else None,
  )
  started = deps.clock()
  for row in rows:
    if deps.budget_ms is not None and deps.clock() - started > deps.budget_ms:
      summary["complete"] = False
      break
    if not row["provider_case_ref"]:
      continue
    try:
      await _CaseReconcile(deps, row, summary, deps.current()).run()
      await land(deps.session)
    except Exception as error:
      await deps.session.rollback()
      summary["failed"] += 1
      deps.logger().warning("collection case reconcile failed", caseId=row["id"], error=failure_text(error))
  return summary


@dataclass(frozen=True, slots=True)
class _CaseReconcile:
  deps: ReconcileDeps
  row: Row
  summary: dict[str, Any]
  now: datetime

  async def run(self) -> None:
    """Each step lands: what an earlier one recorded (a report sent again) stands when a later one fails."""
    session, row = self.deps.session, self.row
    connection = await load_connection_by_id(session, row["company_id"], row["connection_id"])
    if connection is None:
      return
    adapter = adapter_for_connection(self.deps.adapter_for, connection)
    ctx = call_context(row["company_id"], connection)
    # What the provider says now (this also acknowledges the reports it lists).
    try:
      snapshot = await adapter.get_case(ctx, {"caseRef": row["provider_case_ref"]})
    except CollectionsError as error:
      self.summary["failed"] += 1
      await record_case_sync_error(session, row, error.code)
      return
    current = (await apply_case_snapshot(session, row, snapshot, now=self.now)).row
    await land(session)
    self.summary["checked"] += 1
    if not current["is_open"]:
      return
    forwards = await read_rows(
      session,
      """SELECT id, kind, invoice_payment_id, amount, payment_date, status, request_amount, sent_amount, forwarded_at, acknowledged_at,
                resent_at, lease_until, updated_at
           FROM collection_payment_forwards WHERE company_id = CAST(:c AS uuid) AND case_id = CAST(:i AS uuid)""",
      c=row["company_id"],
      i=row["id"],
    )
    await self._resend_unlisted(adapter, ctx, forwards)
    await self._compare(current, snapshot, forwards)

  async def _resend_unlisted(self, adapter: CollectionsAdapter, ctx: CollectionsCallContext, forwards: list[Row]) -> None:
    """Reports the provider has not listed within a day: once more, same key, same body."""
    before = self.now - timedelta(milliseconds=UNACKNOWLEDGED_RESEND_MS)
    for f in forwards:
      if (
        f["kind"] != "payment"
        or f["status"] != "forwarded"
        or f["acknowledged_at"] is not None
        or f["resent_at"] is not None
        or f["request_amount"] is None
        or not f["invoice_payment_id"]
        or not f["forwarded_at"]
        or datetime.fromisoformat(f["forwarded_at"]) > before
      ):
        continue
      try:
        await adapter.register_payment(
          ctx,
          {
            "idempotencyKey": f["id"],
            "caseRef": self.row["provider_case_ref"],
            "paymentRef": f["invoice_payment_id"],
            "date": f["payment_date"],
            "amount": round_ore(f["request_amount"]),
            "description": None,
          },
        )
        self.summary["resent"] += 1
      except Exception as error:
        code = error.code if isinstance(error, CollectionsError) else failure_text(error)
        self.deps.logger().warning("collection forward resend failed", forwardId=f["id"], code=code)
      # Once only, whatever the answer: the comparison catches a report that never arrived.
      c = _FORWARDS.c
      await update_rows(self.deps.session, CollectionPaymentForward, {"resent_at": self.now}, c.id == f["id"], c.resent_at.is_(None))
      await land(self.deps.session)

  def _settling(self, forwards: list[Row]) -> bool:
    """A forward in flight, or finished a moment ago, may not show in the snapshot yet. Only a live lease counts as in flight: a drain
    that died leaves a lease that ran out (on a row skipped meanwhile, for good), which must not hold the comparison off forever."""
    settled_before = self.now - timedelta(milliseconds=FORWARD_SETTLE_MS)
    return any(
      (f["lease_until"] is not None and datetime.fromisoformat(f["lease_until"]) > self.now) or datetime.fromisoformat(f["updated_at"]) > settled_before
      for f in forwards
    )

  async def _compare(self, current: Row, snapshot: Mapping[str, Any], forwards: list[Row]) -> None:
    """The provider's remaining principal against the books."""
    session, row = self.deps.session, self.row
    if self._settling(forwards):
      return
    try:
      ledger_remaining = (await load_ledger_remaining(session, row["company_id"], row["invoice_id"])).ledger_remaining
    except HandoverNotFoundError:
      return
    expected = expected_provider_principal(
      ledger_remaining=ledger_remaining, forwards=forwards, collected_unbooked=await _collected_unbooked(session, current, snapshot)
    )
    provider = round_ore(snapshot["outstandingPrincipal"])
    difference = round_ore(provider - expected)
    mismatch = difference if difference != 0 else None
    before = row["outstanding_mismatch"]
    await update_rows(
      session,
      CollectionCase,
      {"outstanding_mismatch": mismatch, "outstanding_expected": None if mismatch is None else expected, "last_reconciled_at": self.now},
      _CASES.c.id == row["id"],
    )

    if mismatch is None:
      if before is not None:
        await self._trail(current, "cleared")
      return
    self.summary["mismatched"] += 1
    if before == mismatch:
      return

    # New, or a different difference: the provider claims more than the books, so pause.
    label = "mismatch"
    if mismatch > 0:
      key = f"{row['id']}:reconcile:{today_iso_stockholm(self.now)}"
      paused = await pause_case_automatically(self.deps, current, idempotency_key=key, reason="outstanding_mismatch")
      if paused.outcome == "paused":
        self.summary["paused"] += 1
        label = "mismatch_paused"
    self.deps.logger().warning("collection case outstanding differs from the books", caseId=row["id"], difference=mismatch)
    await self._trail(current, label, amount=mismatch, raw={"provider_outstanding": provider, "expected": expected, "ledger_remaining": ledger_remaining})

  async def _trail(self, current: Row, label: str, *, amount: Decimal | None = None, raw: dict[str, Any] | None = None) -> None:
    at = iso_string(self.now)
    await append_case_events(
      self.deps.session,
      current,
      [
        {
          "kind": "other",
          "label": label,
          "occurredAt": at,
          "direction": "internal",
          "amount": amount,
          "providerEventRef": f"{RECONCILE_EVENT_PREFIX}{self.row['id']}:{at}:{label}",
          "raw": raw,
        }
      ],
    )
