"""Port of src/lib/collections/forwarding.ts: reporting payments and credit notes to the collections provider
(collection_payment_forwards), with the RPCs it calls: claim_collection_forwards, finish_collection_forward and
seed_collection_forwards (migration 20261012030400_collection_payment_forwards.sql).

Triggers fill the outbox from every write path; this drain sends it. It runs from the sync cron every ten minutes and right
after a payment request committed (collection_forward_hook), whatever the start gates say: telling the provider that the customer
paid is a duty toward an open case, never new work.

Each row is claimed under a lease (at most one row per case per claim, a revert first, then in order), sent once with the row's
id as the idempotency key and the invoice_payments row id as the payment's reference at the provider, and finished with the
lease token. A report is capped at the provider's remaining principal (its direct-payment call covers principal only); the part
above it, and any part the provider still ignores, is recorded on the row, where it raises an Att göra row.

The drain commits as it goes (collections_service_deps.land): a claim, and the amount a request carries, are stored before the
provider is called, as each of Accounted's writes was a request of its own.
"""

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, TypedDict, cast
from uuid import UUID

import structlog
from sqlalchemy import TextClause, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.uuid import is_uuid
from api.common.js_error import js_slice
from api.common.observability.redact import iso_string
from api.invoices.collections_case import NewCaseEvent, append_case_events, load_case_by_id
from api.invoices.collections_errors import COLLECTIONS_UNAVAILABLE, CONNECTOR_PROTOCOL_ERROR, CollectionsError
from api.invoices.collections_rows import Row, failure_text, read_row, read_rows, table_of, update_rows
from api.invoices.collections_service_deps import AdapterFor, adapter_for_connection, call_context, land, load_connection_by_id
from api.logging import Logger
from api.models.platform import CollectionCase, CollectionPaymentForward
from api.money import round_ore

_default_log: Logger = structlog.get_logger("collections/forwarding")

FORWARD_MAX_ATTEMPTS = 8
"""Attempts before a row is given up on and handed to a person (Att göra, forward_failed)."""
FORWARD_BACKOFF_MS = (60_000, 5 * 60_000, 30 * 60_000, 2 * 3_600_000, 12 * 3_600_000)
"""Rest after the 1st, 2nd, ... failed attempt: 1, 5, 30 minutes, 2 hours, then 12 hours."""
FORWARD_LEASE_SECONDS = 120
"""Longer than one Connect call (30 s) with room to finish the row."""
FORWARD_CLAIM_LIMIT = 50
FORWARD_MAX_ROUNDS = 10
"""One row per case per claim, so a case with several rows needs several rounds."""
CLOSED_PAID_REACH = timedelta(days=90)
"""How long a case closed as paid still takes reports and reverts: the same reach as collection_forward_case_for_invoice and
reconcile_collection_forwards."""

_CASES = table_of(CollectionCase).c
_FORWARDS = table_of(CollectionPaymentForward).c


def within_closed_paid_reach(closed_at: str | None, now: datetime) -> bool:
  """Whether a case closed as paid at `closed_at` is still within that reach."""
  return closed_at is not None and datetime.fromisoformat(closed_at) > now - CLOSED_PAID_REACH


def forward_backoff_ms(attempts: int) -> int:
  """How long a row rests after its n-th failed attempt (n >= 1)."""
  return FORWARD_BACKOFF_MS[min(max(attempts, 1), len(FORWARD_BACKOFF_MS)) - 1]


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


_CLAIM = text("""
  WITH heads AS (
    SELECT DISTINCT ON (f.case_id) f.id AS head_id
      FROM collection_payment_forwards f
     WHERE f.status IN ('pending', 'revert_pending') AND (CAST(:company AS uuid) IS NULL OR f.company_id = CAST(:company AS uuid))
     ORDER BY f.case_id, (f.status = 'revert_pending') DESC, f.created_at, f.id
  ),
  due AS (
    SELECT f.id AS due_id
      FROM collection_payment_forwards f
      JOIN heads h ON h.head_id = f.id
      JOIN collection_cases c ON c.id = f.case_id
     WHERE f.status IN ('pending', 'revert_pending')
       AND (f.next_attempt_at IS NULL OR f.next_attempt_at <= now())
       AND (f.lease_until IS NULL OR f.lease_until < now())
       AND c.submission_status = 'registered'
       AND c.provider_case_ref IS NOT NULL
     ORDER BY f.created_at, f.id
     LIMIT CAST(:limit AS integer)
     FOR UPDATE OF f SKIP LOCKED
  )
  UPDATE collection_payment_forwards f
     SET lease_until = now() + make_interval(secs => CAST(:lease AS integer)), lease_token = gen_random_uuid(), attempts = f.attempts + 1
    FROM due
   WHERE f.id = due.due_id
  RETURNING f.id, f.company_id, f.case_id, f.kind, f.invoice_payment_id, f.credit_invoice_id, f.amount, f.payment_date, f.status,
            f.attempts, f.request_amount, f.sent_amount, f.lease_token
""")


async def claim_collection_forwards(session: AsyncSession, limit: int, lease_seconds: int, company_id: Any | None = None) -> list[ClaimedForward]:
  """Lease up to `limit` forwards for `lease_seconds`: per case only its head (a revert_pending row first, then the
  oldest pending), only when the head is due (next_attempt_at passed, no live lease) and the case is registered with a
  provider reference; rows another caller holds are skipped. Each claimed row gets a new lease_token and attempts + 1."""
  if not 1 <= limit <= 500:
    raise ValueError("p_limit must be between 1 and 500")
  if not 10 <= lease_seconds <= 3600:
    raise ValueError("p_lease_seconds must be between 10 and 3600")
  rows = await session.execute(_CLAIM, {"limit": limit, "lease": lease_seconds, "company": str(company_id) if company_id else None})
  return [cast(ClaimedForward, dict(row)) for row in rows.mappings()]


def _finished_status(result: ForwardResult, status: str, kind: str) -> FinishStatus:
  if result == "reported":
    # Removed while its report was in flight: the provider holds a payment the books no longer have.
    if status == "skipped" and kind == "payment":
      return "revert_pending"
    # A report finished for a row that is no longer pending changes nothing but the lease.
    return "forwarded" if status in ("pending", "skipped") else cast(FinishStatus, status)
  if result == "reverted":
    return "reverted" if status == "revert_pending" else cast(FinishStatus, status)
  # A row skipped while its report was in flight that did not get through stays skipped; the provider's own list of
  # reported payments is compared with the books by the reconcile.
  if result == "skipped" or status == "skipped":
    return "skipped"
  return "failed" if result == "failed" else cast(FinishStatus, status)


_FINISH = text("""
  UPDATE collection_payment_forwards f
     SET status = CAST(:status AS text), lease_until = NULL, lease_token = NULL,
         next_attempt_at = CAST(:retry_at AS timestamptz),
         last_error = CAST(:error AS text),
         provider_ref = CASE WHEN CAST(:reported AS boolean) THEN left(CAST(:provider_ref AS text), 128) ELSE f.provider_ref END,
         sent_amount = CASE WHEN CAST(:reported AS boolean) THEN round(CAST(:sent AS numeric), 2) ELSE f.sent_amount END,
         ignored_amount = COALESCE(round(CAST(:ignored AS numeric), 2), f.ignored_amount),
         forwarded_at = CASE WHEN CAST(:reported AS boolean) THEN now() ELSE f.forwarded_at END,
         reverted_at = CASE WHEN CAST(:reverted AS boolean) THEN now() ELSE f.reverted_at END,
         attempts = CASE WHEN CAST(:reported AS boolean) AND CAST(:status AS text) = 'revert_pending' THEN 0 ELSE f.attempts END
   WHERE f.id = :id
""")


async def finish_collection_forward(
  session: AsyncSession,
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
  failure of a skipped row stays skipped."""
  if result not in ("reported", "reverted", "retry", "failed", "skipped"):
    raise ValueError(f"unknown result {result}")
  row = (
    await session.execute(text("SELECT status, kind, lease_token FROM collection_payment_forwards WHERE id = :id FOR UPDATE"), {"id": forward_id})
  ).one_or_none()
  if row is None or row.lease_token != lease_token:
    return "lease_lost"
  status = _finished_status(result, row.status, row.kind)
  if result in ("retry", "failed", "skipped"):
    last_error = js_slice(error, 500) if error is not None else None
  else:
    last_error = "payment_removed_in_flight" if status == "revert_pending" else None
  await session.execute(
    _FINISH,
    {
      "id": forward_id,
      "status": status,
      "retry_at": retry_at if result == "retry" else None,
      "error": last_error,
      "reported": result == "reported",
      "reverted": result == "reverted" and status == "reverted",
      "provider_ref": provider_ref,
      "sent": sent_amount,
      "ignored": ignored_amount if result in ("reported", "skipped") else None,
    },
  )
  return status


async def seed_collection_forwards(session: AsyncSession, case_id: UUID, payments: list[dict[str, Any]], credit_notes: list[dict[str, Any]]) -> int:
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


# ── The drain ────────────────────────────────────────────────────────────────────────────────────────────────────


def _wall_clock_ms() -> float:
  return time.time() * 1000


@dataclass(frozen=True, slots=True)
class ForwardDrainDeps:
  session: AsyncSession
  now: Callable[[], datetime] | None = None
  adapter_for: AdapterFor | None = None
  log: Logger | None = None
  # Wall-clock milliseconds for the budget.
  clock: Callable[[], float] = _wall_clock_ms
  # Stop claiming new rows after this long (default: no budget).
  budget_ms: float | None = None

  def current(self) -> datetime:
    return self.now() if self.now else datetime.now(UTC)

  @property
  def logger(self) -> Logger:
    return self.log or _default_log


@dataclass(slots=True)
class ForwardDrainSummary:
  claimed: int = 0
  reported: int = 0
  reverted: int = 0
  skipped: int = 0
  retried: int = 0
  failed: int = 0
  # Rows whose lease ran out before they were finished: another drain holds them.
  lease_lost: int = 0


type _Outcome = Literal["reported", "reverted", "skipped", "retried", "failed", "lease_lost"]


async def drain_collection_forwards(
  deps: ForwardDrainDeps, *, company_id: Any | None = None, limit: int = FORWARD_CLAIM_LIMIT, max_rounds: int = FORWARD_MAX_ROUNDS
) -> ForwardDrainSummary:
  """Send the waiting forwards, only one company's with `company_id` (the hook of a payment request)."""
  summary = ForwardDrainSummary()
  started = deps.clock()
  for _ in range(max_rounds):
    if deps.budget_ms is not None and deps.clock() - started > deps.budget_ms:
      break
    rows = await claim_collection_forwards(deps.session, limit, FORWARD_LEASE_SECONDS, company_id)
    await land(deps.session)
    if not rows:
      break
    summary.claimed += len(rows)
    for row in rows:
      outcome: _Outcome
      try:
        outcome = await _process_forward(deps, row)
        await land(deps.session)
      except Exception as error:
        # A failure of our own (a lookup, the finish call): leave the lease to run out, so the row is claimed again later.
        await deps.session.rollback()
        deps.logger.error(  # noqa: TRY400 (a database error's traceback carries the row's values)
          "collection forward failed unexpectedly", error=failure_text(error), forwardId=str(row["id"]), caseId=str(row["case_id"])
        )
        outcome = "retried"
      setattr(summary, outcome, getattr(summary, outcome) + 1)
  return summary


# Codes after which the provider may hold the request although the call failed: never given up on early.
_AMBIGUOUS_CODES = frozenset({CONNECTOR_PROTOCOL_ERROR, "CONNECTOR_IDEMPOTENCY_IN_FLIGHT"})


def forward_error_is_retryable(error: Exception) -> bool:
  """Whether a failed call is tried again (True) or handed to a person at once (False)."""
  if not isinstance(error, CollectionsError):
    return True
  return error.retryable or error.code == COLLECTIONS_UNAVAILABLE or error.code in _AMBIGUOUS_CODES


async def _skip(deps: ForwardDrainDeps, row: ClaimedForward, error: str, ignored: Decimal | None = None) -> _Outcome:
  status = await finish_collection_forward(deps.session, row["id"], row["lease_token"], "skipped", error=error, ignored_amount=ignored)
  return "lease_lost" if status == "lease_lost" else "skipped"


async def _failed_attempt(deps: ForwardDrainDeps, row: ClaimedForward, error: Exception) -> _Outcome:
  code = error.code if isinstance(error, CollectionsError) else js_slice(failure_text(error), 200)
  give_up = row["attempts"] >= FORWARD_MAX_ATTEMPTS or not forward_error_is_retryable(error)
  deps.logger.warning(
    "collection forward attempt failed", forwardId=str(row["id"]), caseId=str(row["case_id"]), attempts=row["attempts"], code=code, giveUp=give_up
  )
  if give_up:
    status = await finish_collection_forward(deps.session, row["id"], row["lease_token"], "failed", error=code)
  else:
    retry_at = deps.current() + timedelta(milliseconds=forward_backoff_ms(row["attempts"]))
    status = await finish_collection_forward(deps.session, row["id"], row["lease_token"], "retry", error=code, retry_at=retry_at)
  if status == "lease_lost":
    return "lease_lost"
  return "failed" if status == "failed" else "retried"


async def _fix_request_amount(session: AsyncSession, row: ClaimedForward, amount: Decimal) -> bool:
  """Fix the request amount for this row's key before the first call goes out."""
  written = await update_rows(
    session,
    CollectionPaymentForward,
    {"request_amount": amount},
    _FORWARDS.id == row["id"],
    _FORWARDS.lease_token == row["lease_token"],
    _FORWARDS.request_amount.is_(None),
  )
  await land(session)
  return len(written) == 1


async def _move_remaining_principal(deps: ForwardDrainDeps, case_row: Row, delta: Decimal) -> None:
  """The provider's remaining principal as the books last heard it, moved by what this drain reported since. The next case read
  overwrites it with the provider's own figure."""
  if case_row["outstanding_principal"] is None or delta == 0:
    return
  left = round_ore(max(Decimal(0), case_row["outstanding_principal"] + delta))
  try:
    async with deps.session.begin_nested():
      await update_rows(deps.session, CollectionCase, {"outstanding_principal": left}, _CASES.id == case_row["id"])
  except Exception as error:
    deps.logger.warning("collection case remaining principal not updated", caseId=case_row["id"], error=failure_text(error))


async def _record_events(deps: ForwardDrainDeps, case_row: Row, events: list[NewCaseEvent]) -> None:
  """The row is finished; its timeline entry is a convenience the next attempt does not repeat."""
  try:
    async with deps.session.begin_nested():
      await append_case_events(deps.session, case_row, events)
  except Exception as error:
    deps.logger.warning("collection forward event not recorded", caseId=case_row["id"], error=failure_text(error))


def _forward_event(row: ClaimedForward, kind: str, label: str, amount: Decimal, now: datetime, ref: str) -> NewCaseEvent:
  return {
    "kind": kind,
    "label": label,
    "occurredAt": iso_string(now),
    "direction": "internal",
    "amount": amount,
    "providerEventRef": f"forward:{row['id']}:{ref}",
  }


def _excess_event(row: ClaimedForward, amount: Decimal, now: datetime) -> NewCaseEvent:
  return _forward_event(row, _report_kind(row), "excess", amount, now, "excess")


def _report_kind(row: ClaimedForward) -> str:
  return "payment_forwarded" if row["kind"] == "payment" else "credit_forwarded"


def capped_forward_amount(amount: Decimal, remaining_principal: Decimal | None) -> Decimal:
  """The amount a report may carry: capped at the provider's remaining principal when the books know it. The rest is what the
  provider would ignore anyway."""
  whole = round_ore(amount)
  if remaining_principal is None:
    return whole
  return round_ore(max(Decimal(0), min(whole, round_ore(remaining_principal))))


async def _process_forward(deps: ForwardDrainDeps, row: ClaimedForward) -> _Outcome:
  session, now = deps.session, deps.current()
  case_row = await load_case_by_id(session, row["company_id"], str(row["case_id"]))
  if case_row is None or not case_row["provider_case_ref"]:
    return await _skip(deps, row, "case_missing")
  # A case the provider closed for any reason but payment holds nothing more to collect: nothing to report or drop. A case closed
  # as paid still takes a revert (an unmatched payment reopens the claim) and what follows it, for as long as a new payment row on
  # the invoice is still reported to it (collection_forward_case_for_invoice: 90 days). Past that, a revert would reopen the claim
  # while the rematched payment never follows it, and the customer would be dunned for an invoice that is paid.
  if not case_row["is_open"] and (case_row["close_reason"] != "paid" or not within_closed_paid_reach(case_row["closed_at"], now)):
    return await _skip(deps, row, "case_closed")

  connection = await load_connection_by_id(session, case_row["company_id"], case_row["connection_id"])
  if connection is None:
    return await _failed_attempt(deps, row, RuntimeError("collection connection missing"))
  try:
    adapter = adapter_for_connection(deps.adapter_for, connection)
  except Exception as error:
    return await _failed_attempt(deps, row, error)
  ctx = call_context(case_row["company_id"], connection)
  key, case_ref, day = str(row["id"]), case_row["provider_case_ref"], row["payment_date"].isoformat()

  if row["status"] == "revert_pending":
    amount = round_ore(row["sent_amount"] if row["sent_amount"] is not None else row["amount"])
    if amount > 0:
      await land(session)
      try:
        await adapter.revert_payment(
          ctx,
          {
            "idempotencyKey": f"{key}:revert",
            "caseRef": case_ref,
            "paymentRef": str(row["invoice_payment_id"]),
            "date": day,
            "amount": amount,
            "description": None,
          },
        )
      except Exception as error:
        return await _failed_attempt(deps, row, error)
    if await finish_collection_forward(session, row["id"], row["lease_token"], "reverted") == "lease_lost":
      return "lease_lost"
    await _move_remaining_principal(deps, case_row, amount)
    await _record_events(deps, case_row, [_forward_event(row, "payment_reverted", "reverted", amount, now, "reverted")])
    return "reverted"

  # A report. The amount is fixed at the first attempt so every retry sends the same body under the same key.
  request_amount = row["request_amount"]
  if request_amount is None:
    request_amount = capped_forward_amount(row["amount"], case_row["outstanding_principal"])
    if request_amount <= 0:
      whole = round_ore(row["amount"])
      outcome = await _skip(deps, row, "above_remaining_principal", whole)
      if outcome == "skipped":
        await _record_events(deps, case_row, [_excess_event(row, whole, now)])
      return outcome
    if not await _fix_request_amount(session, row, request_amount):
      # The lease ran out between the claim and here.
      return "lease_lost"
  else:
    await land(session)

  try:
    if row["kind"] == "payment":
      receipt = await adapter.register_payment(
        ctx,
        {
          "idempotencyKey": key,
          "caseRef": case_ref,
          "paymentRef": str(row["invoice_payment_id"]),
          "date": day,
          "amount": request_amount,
          "description": None,
        },
      )
    else:
      receipt = await adapter.register_credit_note(
        ctx, {"idempotencyKey": key, "caseRef": case_ref, "creditRef": str(row["credit_invoice_id"]), "date": day, "amount": request_amount}
      )
  except Exception as error:
    return await _failed_attempt(deps, row, error)
  if not receipt["accepted"]:
    return await _failed_attempt(deps, row, RuntimeError("provider_not_accepted"))

  provider_ignored = round_ore(min(request_amount, max(Decimal(0), receipt["ignoredAmount"])))
  sent = round_ore(request_amount - provider_ignored)
  ignored = round_ore(round_ore(row["amount"]) - sent)
  status = await finish_collection_forward(
    session, row["id"], row["lease_token"], "reported", provider_ref=receipt["providerRef"], sent_amount=sent, ignored_amount=ignored
  )
  if status == "lease_lost":
    return "lease_lost"
  await _move_remaining_principal(deps, case_row, -sent)
  events: list[NewCaseEvent] = []
  if sent > 0:
    events.append(_forward_event(row, _report_kind(row), "reported" if row["kind"] == "payment" else "credit", sent, now, "reported"))
  if ignored > 0:
    events.append(_excess_event(row, ignored, now))
  await _record_events(deps, case_row, events)
  return "reported"


# ── What a person sees and does about a forward (the case card, Att göra) ────────────────────────────────────────


class ForwardIssueView(TypedDict):
  """A forward a person should know about."""

  id: str
  kind: str
  # failed: the drain gave up (Att göra until retried or marked handled). excess: part of it is above what the provider still
  # claims, so the customer may have paid twice (Att göra until marked handled). retrying: the last attempt failed and the next
  # one is scheduled.
  issue: Literal["failed", "excess", "retrying"]
  # Whether the report or its revert (the payment was removed) is the one that failed.
  operation: Literal["report", "revert"]
  amount: Decimal
  ignoredAmount: Decimal | None
  paymentDate: str
  lastError: str | None


def forward_issue_of(row: Mapping[str, Any]) -> ForwardIssueView | None:
  status, ignored = row["status"], row["ignored_amount"]
  unresolved = row["attention_resolved_at"] is None
  issue: Literal["failed", "excess", "retrying"]
  if unresolved and status == "failed":
    issue = "failed"
  elif unresolved and status in ("forwarded", "skipped") and (ignored or 0) > 0:
    issue = "excess"
  elif status in ("pending", "revert_pending") and row["last_error"] is not None and row["attempts"] > 0:
    issue = "retrying"
  else:
    return None
  return {
    "id": row["id"],
    "kind": row["kind"],
    "issue": issue,
    "operation": "revert" if status == "revert_pending" or (status == "failed" and row["forwarded_at"] is not None) else "report",
    "amount": row["amount"],
    "ignoredAmount": ignored,
    "paymentDate": row["payment_date"],
    "lastError": row["last_error"],
  }


_ISSUE_COLUMNS = (
  "f.id, f.case_id, f.kind, f.amount, f.payment_date, f.status, f.attempts, f.last_error, f.ignored_amount, f.forwarded_at, f.attention_resolved_at"
)
# The forwards of every case the invoice had: a forward must be one of this invoice's cases (the route names the invoice).
_INVOICE_FORWARDS = f"""
  SELECT {_ISSUE_COLUMNS} FROM collection_payment_forwards f
    JOIN collection_cases c ON c.id = f.case_id AND c.company_id = f.company_id
   WHERE f.company_id = CAST(:c AS uuid) AND c.invoice_id = CAST(:i AS uuid)
"""


async def load_forward_issues(session: AsyncSession, company_id: Any, invoice_id: str) -> list[ForwardIssueView]:
  """The forwards of every case the invoice had that a person should know about, newest first."""
  rows = await read_rows(session, f"{_INVOICE_FORWARDS} ORDER BY f.created_at DESC LIMIT 200", c=str(company_id), i=invoice_id)
  return [issue for row in rows if (issue := forward_issue_of(row)) is not None]


async def act_on_forward_issue(
  session: AsyncSession, *, company_id: Any, invoice_id: str, forward_id: str, action: Literal["retry", "resolve"], user_id: Any, now: datetime | None = None
) -> dict[str, Any]:
  """A person's answer to a forward issue: try a failed report or revert again (it goes back in the outbox with a fresh attempt
  count), or mark a failed or partly ignored one as handled (it leaves Att göra). Obligation work: it runs whatever the start
  gates say. {ok: True}, or {ok: False, code}."""
  row = await read_row(session, f"{_INVOICE_FORWARDS} AND f.id = CAST(:f AS uuid)", c=str(company_id), i=invoice_id, f=forward_id)
  if row is None:
    return {"ok": False, "code": "COLLECTION_FORWARD_NOT_FOUND"}
  view = forward_issue_of(row)
  issue = view["issue"] if view else None
  not_actionable = {"ok": False, "code": "COLLECTION_FORWARD_NOT_ACTIONABLE"}

  if action == "retry":
    if issue != "failed":
      return not_actionable
    again = {"status": "pending" if row["forwarded_at"] is None else "revert_pending", "attempts": 0, "next_attempt_at": None, "last_error": None}
    updated = await update_rows(session, CollectionPaymentForward, again, _FORWARDS.id == row["id"], _FORWARDS.status == "failed")
    return {"ok": True} if updated else not_actionable

  if issue not in ("failed", "excess"):
    return not_actionable
  handled = {"attention_resolved_at": iso_string(now or datetime.now(UTC)), "attention_resolved_by": str(user_id)}
  updated = await update_rows(session, CollectionPaymentForward, handled, _FORWARDS.id == row["id"], _FORWARDS.attention_resolved_at.is_(None))
  return {"ok": True} if updated else not_actionable
