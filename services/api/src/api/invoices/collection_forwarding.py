"""The payment-forward outbox drain of collections: the claim_collection_forwards, finish_collection_forward and
seed_collection_forwards RPCs (migration 20261012030400_collection_payment_forwards.sql; db_objects: platform,
python_service; called by src/lib/collections/forwarding.ts).

The seed is ported (invoicing.api.16, for the handover), and forwarding.ts' caseForwardState and loadCaseForwardState
(invoicing.api.17, with case-reload.test.ts). The others are stubs (PLAN 4.10), needed by platform.tests.06
(tests/integrity/test_pg_collection_payment_forwards.py); invoicing.api.18 ports them with forwarding.ts.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import TextClause, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.uuid import is_uuid
from api.common.port_stub import PortStub
from api.invoices.collections_rows import read_row, read_rows
from api.money import round_ore

ForwardResult = Literal["reported", "reverted", "retry", "failed", "skipped"]
FinishStatus = Literal["lease_lost", "forwarded", "revert_pending", "reverted", "pending", "failed", "skipped"]


class ClaimedForward(TypedDict):
  id: UUID
  company_id: UUID
  case_id: UUID
  kind: str
  invoice_payment_id: UUID | None
  credit_invoice_id: UUID | None
  amount: Decimal
  payment_date: date
  status: str
  attempts: int
  request_amount: Decimal | None
  sent_amount: Decimal | None
  lease_token: UUID


class CollectionCaseNotFoundError(Exception):
  def __init__(self) -> None:
    super().__init__("COLLECTION_CASE_NOT_FOUND")


@dataclass(frozen=True, slots=True)
class CaseForwardState:
  """Where a case's reports stand for the card and its refresh."""

  in_flight: bool
  """A report or revert due now has not reached the provider yet (the drain runs after the request)."""
  reported_since: bool
  """A report or revert reached the provider after the stored snapshot: the snapshot's amounts are out of date."""


NO_CASE_FORWARDS = CaseForwardState(in_flight=False, reported_since=False)


def case_forward_state(rows: Sequence[Mapping[str, Any]], snapshot_at: str | None, now: datetime) -> CaseForwardState:
  """caseForwardState, over {status, next_attempt_at, forwarded_at, reverted_at} with ISO timestamps."""
  since = None if snapshot_at is None else datetime.fromisoformat(snapshot_at)

  def after(at: str | None) -> bool:
    return at is not None and (since is None or datetime.fromisoformat(at) > since)

  return CaseForwardState(
    in_flight=any(
      r["status"] in ("pending", "revert_pending") and (r["next_attempt_at"] is None or datetime.fromisoformat(r["next_attempt_at"]) <= now) for r in rows
    ),
    reported_since=any((r["status"] == "forwarded" and after(r["forwarded_at"])) or (r["status"] == "reverted" and after(r["reverted_at"])) for r in rows),
  )


async def load_case_forward_state(session: AsyncSession, company_id: Any, case_id: str, snapshot_at: str | None, now: datetime) -> CaseForwardState:
  rows = await read_rows(
    session,
    """SELECT status, next_attempt_at, forwarded_at, reverted_at FROM collection_payment_forwards
       WHERE company_id = CAST(:c AS uuid) AND case_id = CAST(:i AS uuid)""",
    c=str(company_id),
    i=case_id,
  )
  return case_forward_state(rows, snapshot_at, now)


def _seed_sql(kind: str, ref_column: str) -> TextClause:
  return text(f"""
    INSERT INTO collection_payment_forwards
      (company_id, case_id, kind, {ref_column}, amount, payment_date, status, sent_amount, ignored_amount, forwarded_at)
    VALUES (CAST(:company AS uuid), CAST(:case AS uuid), '{kind}', CAST(:ref AS uuid), :amount, :day, :status, :amount, 0, now())
    ON CONFLICT (case_id, {ref_column}) WHERE kind = '{kind}' DO UPDATE
      SET status = 'forwarded', sent_amount = EXCLUDED.sent_amount, ignored_amount = 0, forwarded_at = EXCLUDED.forwarded_at,
          next_attempt_at = NULL, lease_until = NULL, lease_token = NULL
      WHERE collection_payment_forwards.status = 'pending'
  """)


_SEED_PAYMENT = _seed_sql("payment", "invoice_payment_id")
_SEED_CREDIT = _seed_sql("credit_note", "credit_invoice_id")


async def claim_collection_forwards(session: Any, limit: int, lease_seconds: int, company_id: UUID | None = None) -> list[ClaimedForward]:
  """Lease up to `limit` forwards for `lease_seconds`: per case only its head (a revert_pending row first, then the
  oldest pending), only when the head is due (next_attempt_at passed, no live lease) and the case is registered with a
  provider reference; rows another caller holds are skipped (FOR UPDATE SKIP LOCKED). Each claimed row gets a new
  lease_token and attempts + 1. Refuses `p_limit must be between 1 and 500` and `p_lease_seconds must be between 10
  and 3600` (invalid_parameter_value)."""
  raise PortStub("supabase/migrations/20261012030400_collection_payment_forwards.sql:claim_collection_forwards")


async def finish_collection_forward(
  session: Any,
  forward_id: UUID,
  lease_token: UUID,
  result: ForwardResult,
  provider_ref: str | None = None,
  sent_amount: Decimal | None = None,
  ignored_amount: Decimal | None = None,
  error: str | None = None,
  retry_at: datetime | None = None,
) -> FinishStatus:
  """Finish a claimed forward with what the provider answered and return its new status: 'lease_lost' when the row
  is gone or the token is not its lease; a report of a payment removed in flight becomes revert_pending
  (last_error payment_removed_in_flight); retry keeps the status and rests the row until `retry_at`; a retry or
  failure of a skipped row stays skipped. Clears the lease and records provider_ref, sent and ignored amounts
  (rounded to öre) and forwarded_at/reverted_at as the SQL did. Refuses an unknown result."""
  raise PortStub("supabase/migrations/20261012030400_collection_payment_forwards.sql:finish_collection_forward")


async def seed_collection_forwards(session: Any, case_id: UUID, payments: list[dict[str, Any]], credit_notes: list[dict[str, Any]]) -> int:
  """Record what the handover request already told the provider ({paymentRef, date, amount} and {creditRef, date,
  amount} items) as forwarded, a payment ref whose row is gone as revert_pending, and turn a pending row of a seeded
  payment or credit note into forwarded (never a second report). Refs that are not uuids, amounts that are not
  positive, payment rows of another invoice or company and credit notes not crediting the case's invoice are
  skipped. Returns the number of items written. Refuses COLLECTION_CASE_NOT_FOUND."""
  case = await read_row(session, "SELECT id, company_id, invoice_id FROM collection_cases WHERE id = CAST(:i AS uuid) FOR UPDATE", i=str(case_id))
  if case is None:
    raise CollectionCaseNotFoundError
  key = {"case": case["id"], "company": case["company_id"], "invoice": case["invoice_id"]}
  written = 0
  for payment in payments:
    ref, amount = payment["paymentRef"], round_ore(payment["amount"])
    if not is_uuid(ref) or amount <= 0:
      continue
    row = await read_row(session, "SELECT invoice_id, company_id FROM invoice_payments WHERE id = CAST(:r AS uuid)", r=ref)
    # A payment row of another invoice is never this case's to report or revert.
    if row is not None and (row["invoice_id"], row["company_id"]) != (key["invoice"], key["company"]):
      continue
    status = "forwarded" if row is not None else "revert_pending"
    await session.execute(_SEED_PAYMENT, {**key, "ref": ref, "amount": amount, "day": date.fromisoformat(payment["date"]), "status": status})
    written += 1
  for credit in credit_notes:
    ref, amount = credit["creditRef"], round_ore(credit["amount"])
    if not is_uuid(ref) or amount <= 0:
      continue
    credits_the_invoice = await read_row(
      session,
      "SELECT 1 AS ok FROM invoices WHERE id = CAST(:r AS uuid) AND company_id = CAST(:c AS uuid) AND credited_invoice_id = CAST(:i AS uuid)",
      r=ref,
      c=key["company"],
      i=key["invoice"],
    )
    if credits_the_invoice is None:
      continue
    await session.execute(_SEED_CREDIT, {**key, "ref": ref, "amount": amount, "day": date.fromisoformat(credit["date"]), "status": "forwarded"})
    written += 1
  return written


async def seed_forwards_at_registration(session: AsyncSession, case_id: str, request: Mapping[str, Any]) -> None:
  """seedForwardsAtRegistration: what the handover request reported is recorded as forwarded."""
  if request["priorPayments"] or request["priorCredits"]:
    await seed_collection_forwards(session, UUID(case_id), request["priorPayments"], request["priorCredits"])


def schedule_collection_forward_drain(session: Any, company_id: UUID | str | None) -> None:
  """src/lib/collections/forward-hook.ts scheduleCollectionForwardDrain: report the company's waiting payment and
  credit-note forwards to the collections provider once this request has answered. Behaving stub: nothing is scheduled,
  the sync cron drains the outbox (invoicing.api.18)."""


async def act_on_forward_issue(
  session: Any, *, company_id: Any, invoice_id: str, forward_id: str, action: Literal["retry", "resolve"], user_id: Any
) -> dict[str, Any]:
  """src/lib/collections/forwarding.ts actOnForwardIssue: send a failed report or revert again, or mark it handled;
  `{ok: True}`, or `{ok: False, code}` with code COLLECTION_FORWARD_NOT_FOUND or COLLECTION_FORWARD_NOT_ACTIONABLE."""
  raise PortStub("src/lib/collections/forwarding.ts:actOnForwardIssue")
