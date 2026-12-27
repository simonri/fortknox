"""Reclaim the share of a ROT/RUT begäran that Skatteverket refused (port of src/lib/invoices/rot-rut-reclaim.ts, ported
early by invoicing.api.02, with the apply_rot_rut_reclaim_invoice RPC ported in here).

Under fakturamodellen the deduction is a fordran on Skatteverket (1513) from the day the invoice is issued. A beslut
that refuses an ärende, fully (avslag) or in part, does not make that fordran disappear: the buyer owes the refused
share (HUSFL 2009:194). One call, for one begäran:
  1. works out the refused share per invoice from the recorded beslut (the split is Skatteverket's, never guessed);
  2. books ONE voucher, debit 1510 / credit 1513 per invoice (create_rot_rut_reclaim_entry, through the engine);
  3. CAS-attaches it to the request (reclaim_journal_entry_id IS NULL);
  4. reopens every invoice for its refused share through apply_rot_rut_reclaim_invoice, which derives
     remaining_amount and status from the same formula as the SQL INSERT guard.

The voucher IS the accounting record: engine failure blocks the whole operation. Everything after it is
best-effort-with-loud-logging, never an unbook; a re-run resumes the legs whose item marker is still unset.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import rot_rut_entries
from api.bookkeeping.link_stamp import link_basis_columns
from api.customers.rot_rut_outstanding import rot_rut_customer_outstanding
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.money import round_ore

_log = structlog.get_logger("invoices/rot-rut-reclaim")

# Invoice statuses a refused share can reopen.
_REOPENABLE_INVOICE_STATUSES = ("paid", *OWED_INVOICE_STATUSES)


class ReclaimRpcError(Exception):
  """A RAISE inside apply_rot_rut_reclaim_invoice (PostgREST's P0001 error): its message."""

  code = "P0001"

  def __init__(self, message: str) -> None:
    super().__init__(message)
    self.message = message


def _num(value: Any) -> Decimal:
  return Decimal(str(value)) if value is not None else Decimal(0)


def compute_refused_shares(request: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """The refused share per item from the recorded beslut, {ok, shares, total}, or {ok: False, code}."""
  if not request.get("decided_at") or request.get("decided_total") is None:
    return {"ok": False, "code": "ROT_RUT_RECLAIM_NO_BESLUT"}
  decided_total = round_ore(_num(request["decided_total"]))
  requested_total = round_ore(_num(request["requested_total"]))
  full_refusal = decided_total <= 0

  shares: list[dict[str, Any]] = []
  for item in items:
    requested = round_ore(_num(item["requested_amount"]))
    if full_refusal:
      decided = Decimal(0)
    elif item.get("decided_amount") is not None:
      decided = round_ore(_num(item["decided_amount"]))
    elif len(items) == 1:
      # One ärende: the request total IS the item's beslut.
      decided = decided_total
    else:
      return {"ok": False, "code": "ROT_RUT_RECLAIM_SPLIT_UNKNOWN"}
    refused = round_ore(max(Decimal(0), min(requested, requested - decided)))
    shares.append({"item_id": str(item["id"]), "invoice_id": str(item["invoice_id"]), "refused": refused})
  # The per-item shares ARE what gets booked, so they must reconcile with the request-level beslut to the öre.
  total = round_ore(sum((s["refused"] for s in shares), Decimal(0)))
  refused_by_header = round_ore(max(Decimal(0), requested_total - decided_total))
  if abs(total - refused_by_header) > Decimal("0.005"):
    return {"ok": False, "code": "ROT_RUT_RECLAIM_SPLIT_UNKNOWN"}
  return {"ok": True, "shares": shares, "total": total}


async def find_rerequested_invoice_ids(session: AsyncSession, company_id: Any, request_id: str, invoice_ids: list[str]) -> list[str]:
  """Invoices of this begäran that sit in ANOTHER live begäran: while re-requested, the refused share is reviewed
  again and must not be booked onto the customer. A database error propagates."""
  if not invoice_ids:
    return []
  rows = await session.execute(
    text("""
      SELECT it.invoice_id FROM rot_rut_payout_request_items it JOIN rot_rut_payout_requests r ON r.id = it.request_id
       WHERE r.company_id = CAST(:c AS uuid) AND it.request_id <> CAST(:r AS uuid) AND it.invoice_id = ANY(CAST(:ids AS uuid[]))
         AND r.status NOT IN ('cancelled', 'rejected')
    """),
    {"c": str(company_id), "r": request_id, "ids": invoice_ids},
  )
  return list(dict.fromkeys(str(row.invoice_id) for row in rows))


async def _apply_reclaim_invoice_rpc(session: AsyncSession, item_id: str, invoice_id: str, company_id: str, reclaimed: Decimal) -> dict[str, Any]:
  """apply_rot_rut_reclaim_invoice (20260907160400): lock the item, request and invoice, validate the amount against all
  three, derive remaining_amount and status, set the item marker; a set marker is an idempotent no-op."""
  if reclaimed is None or reclaimed <= 0:
    raise ReclaimRpcError("apply_rot_rut_reclaim_invoice: reclaimed amount must be positive")
  item = (
    (
      await session.execute(
        text("SELECT * FROM rot_rut_payout_request_items WHERE id = CAST(:i AS uuid) AND invoice_id = CAST(:inv AS uuid) FOR UPDATE"),
        {"i": item_id, "inv": invoice_id},
      )
    )
    .mappings()
    .first()
  )
  if item is None:
    raise ReclaimRpcError(f"apply_rot_rut_reclaim_invoice: item {item_id} not found for invoice {invoice_id}")
  if item["reclaimed_amount"] is not None:
    return {"applied": False}
  request = (
    (
      await session.execute(
        text("SELECT * FROM rot_rut_payout_requests WHERE id = :r AND company_id = CAST(:c AS uuid) FOR UPDATE"), {"r": item["request_id"], "c": company_id}
      )
    )
    .mappings()
    .first()
  )
  if request is None:
    raise ReclaimRpcError(f"apply_rot_rut_reclaim_invoice: request for item {item_id} not found in company {company_id}")
  if request["decided_at"] is None or request["decided_total"] is None:
    raise ReclaimRpcError(f"apply_rot_rut_reclaim_invoice: no beslut recorded on request {request['id']}")
  if request["reclaim_journal_entry_id"] is None:
    raise ReclaimRpcError(f"apply_rot_rut_reclaim_invoice: request {request['id']} has no reclaim voucher")
  invoice = (
    (
      await session.execute(
        text("SELECT * FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"), {"i": invoice_id, "c": company_id}
      )
    )
    .mappings()
    .first()
  )
  if invoice is None:
    raise ReclaimRpcError(f"apply_rot_rut_reclaim_invoice: invoice {invoice_id} not found in company {company_id}")

  # Never more than the item requested, the beslut refused for the request, or the invoice still carries on 1513.
  request_refused = max(Decimal(0), request["requested_total"] - request["decided_total"])
  carried = (invoice["deduction_total"] or Decimal(0)) - (invoice["deduction_reclaimed_total"] or Decimal(0))
  tolerance = Decimal("0.005")
  if reclaimed > item["requested_amount"] + tolerance or reclaimed > request_refused + tolerance or reclaimed > carried + tolerance:
    raise ReclaimRpcError(f"apply_rot_rut_reclaim_invoice: reclaimed amount {reclaimed} exceeds the refused share for item {item_id}")

  # A paid invoice with NULL paid_amount (older settlement paths) has settled its customer share.
  paid = invoice["paid_amount"]
  if paid is None:
    paid = invoice["total"] - (invoice["deduction_total"] or Decimal(0)) if invoice["status"] == "paid" else Decimal(0)
  remaining = rot_rut_customer_outstanding(invoice["total"], paid, invoice["deduction_total"], (invoice["deduction_reclaimed_total"] or Decimal(0)) + reclaimed)
  status = invoice["status"]
  if remaining > 0:
    status = "partially_paid" if paid > 0 else ("overdue" if invoice["status"] == "overdue" else "sent")

  await session.execute(text("UPDATE rot_rut_payout_request_items SET reclaimed_amount = :a WHERE id = CAST(:i AS uuid)"), {"a": reclaimed, "i": item_id})
  await session.execute(
    text("""
      UPDATE invoices SET deduction_reclaimed_total = COALESCE(deduction_reclaimed_total, 0) + :a, remaining_amount = :rem, status = :s
       WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)
    """),
    {"a": reclaimed, "rem": remaining, "s": status, "i": invoice_id, "c": company_id},
  )
  return {"applied": True, "remaining_amount": remaining, "status": status}


def _code(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  outcome: dict[str, Any] = {"ok": False, "kind": "code", "code": code}
  if details is not None:
    outcome["details"] = details
  return outcome


def _error(error: Any, stage: str) -> dict[str, Any]:
  return {"ok": False, "kind": "error", "error": error, "stage": stage}


async def reclaim_rot_rut_refusal(session: AsyncSession, user_id: Any, company_id: Any, *, request_id: str, booking_date: str) -> dict[str, Any]:
  """{ok: True, journal_entry_id, reclaimed_total, invoices} | {ok: False, kind: 'code', code, details?} |
  {ok: False, kind: 'error', error, stage}."""
  company = str(company_id)
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("""
              SELECT id, name, deduction_type, status, requested_total, decided_total, decided_at, reclaim_journal_entry_id
                FROM rot_rut_payout_requests WHERE company_id = CAST(:c AS uuid) AND id = CAST(CAST(:id AS text) AS uuid)
            """),
            {"c": company, "id": request_id},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    return _error(e, "fetch")
  if row is None:
    return _code("ROT_RUT_REQUEST_NOT_FOUND")
  req = dict(row)
  req_id = str(req["id"])

  if req["status"] == "cancelled":
    return _code("ROT_RUT_SETTLE_INVALID_STATE", {"status": req["status"], "reason": "En avbruten begäran har inget beslut att bokföra."})
  # A begäran that already carries its reclaim voucher resumes the legs whose item marker is still NULL.
  resume_journal_entry_id = str(req["reclaim_journal_entry_id"]) if req["reclaim_journal_entry_id"] else None

  try:
    async with session.begin_nested():
      items = [
        dict(r)
        for r in (
          await session.execute(
            text("""
              SELECT it.id, it.invoice_id, it.requested_amount, it.decided_amount, it.reclaimed_amount,
                     (SELECT to_jsonb(x) FROM (SELECT i.id, i.invoice_number, i.status, i.currency, i.total, i.paid_amount, i.deduction_total,
                                                      i.deduction_reclaimed_total, i.journal_entry_id, i.document_type
                                                 FROM invoices i WHERE i.id = it.invoice_id) x) AS invoice
                FROM rot_rut_payout_request_items it WHERE it.request_id = CAST(:r AS uuid)
            """),
            {"r": req_id},
          )
        )
        .mappings()
        .all()
      ]
  except DBAPIError as e:
    return _error(e, "fetch")

  computed = compute_refused_shares(req, items)
  if not computed["ok"]:
    return _code(computed["code"], {"request_id": req_id})
  refused_shares = [share for share in computed["shares"] if share["refused"] > 0]
  if not refused_shares or computed["total"] <= 0:
    return _code("ROT_RUT_RECLAIM_NOTHING_REFUSED", {"requested_total": req["requested_total"], "decided_total": req["decided_total"]})

  item_by_id = {str(item["id"]): item for item in items}
  shares = [s for s in refused_shares if item_by_id[s["item_id"]]["reclaimed_amount"] is None] if resume_journal_entry_id else refused_shares
  if resume_journal_entry_id and not shares:
    return _code("ROT_RUT_RECLAIM_ALREADY_DONE", {"journal_entry_id": resume_journal_entry_id})

  # An invoice Skatteverket is reviewing again keeps its refused share on 1513 until that beslut lands.
  try:
    async with session.begin_nested():
      rerequested = await find_rerequested_invoice_ids(session, company, req_id, [s["invoice_id"] for s in shares])
  except DBAPIError as e:
    return _error(e, "fetch")
  if rerequested:
    return _code("ROT_RUT_RECLAIM_INVOICE_REREQUESTED", {"invoice_ids": rerequested})

  # Every invoice must be able to carry the fordran before anything books.
  legs: list[dict[str, Any]] = []
  for share in shares:
    item = item_by_id[share["item_id"]]
    invoice = item["invoice"]
    if not invoice:
      return _code("ROT_RUT_RECLAIM_INVOICE_NOT_OPEN", {"invoice_id": share["invoice_id"], "reason": "invoice row missing"})
    if (invoice.get("currency") or "SEK").upper() != "SEK":
      return _code("ROT_RUT_RECLAIM_CURRENCY", {"invoice_id": invoice["id"], "currency": invoice.get("currency")})
    if invoice["status"] not in _REOPENABLE_INVOICE_STATUSES:
      return _code("ROT_RUT_RECLAIM_INVOICE_NOT_OPEN", {"invoice_id": invoice["id"], "status": invoice["status"]})
    # No verifikat means no 1513 debit exists for this invoice: nothing to move.
    if not invoice.get("journal_entry_id"):
      return _code("ROT_RUT_RECLAIM_INVOICE_NOT_BOOKED", {"invoice_id": invoice["id"]})
    deduction = round_ore(_num(invoice.get("deduction_total")))
    already_reclaimed = round_ore(_num(invoice.get("deduction_reclaimed_total")))
    headroom = round_ore(deduction - already_reclaimed)
    if share["refused"] > headroom + Decimal("0.005"):
      return _code(
        "ROT_RUT_RECLAIM_NOTHING_REFUSED",
        {
          "invoice_id": invoice["id"],
          "refused": share["refused"],
          "deduction_total": deduction,
          "deduction_reclaimed_total": already_reclaimed,
          "reason": "refused share exceeds the deduction booked on 1513",
        },
      )
    legs.append({"invoice_id": invoice["id"], "invoice_number": invoice.get("invoice_number"), "amount": share["refused"], "item": item, "invoice": invoice})

  if resume_journal_entry_id:
    journal_entry_id = resume_journal_entry_id
    _log.warning(
      "rot/rut reclaim resuming: voucher exists, completing unapplied invoice legs",
      payoutRequestId=req_id,
      journalEntryId=journal_entry_id,
      pendingInvoiceIds=[leg["invoice_id"] for leg in legs],
    )
  else:
    # The voucher is the accounting record: engine failure must block.
    try:
      entry = await rot_rut_entries.create_rot_rut_reclaim_entry(
        session,
        company,
        user_id,
        {
          "requestId": req_id,
          "requestName": req["name"],
          "deductionType": req["deduction_type"],
          "bookingDate": booking_date,
          "legs": [{"invoiceId": leg["invoice_id"], "invoiceNumber": leg["invoice_number"], "amount": leg["amount"]} for leg in legs],
        },
        # The posting port's event: the person (or the approved operation) booked the refused share back.
        lambda: {"link_basis": link_basis_columns("user_created")},
      )
      journal_entry_id = str(entry["id"])
    except Exception as engine_error:
      return _error(engine_error, "book")

    # CAS on reclaim_journal_entry_id IS NULL: a concurrent reclaim must not reopen the invoices twice.
    try:
      async with session.begin_nested():
        attached = (
          await session.execute(
            text("""
              UPDATE rot_rut_payout_requests SET reclaim_journal_entry_id = CAST(:je AS uuid), reclaimed_at = :at
               WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid) AND reclaim_journal_entry_id IS NULL RETURNING id
            """),
            {"je": journal_entry_id, "at": datetime.now(UTC), "c": company, "id": req_id},
          )
        ).first()
    except DBAPIError as attach_error:
      _log.error("rot/rut reclaim entry booked but request update failed", error=repr(attach_error), journalEntryId=journal_entry_id, payoutRequestId=req_id)
      return _error(attach_error, "update")
    if attached is None:
      _log.error("rot/rut reclaim entry booked but request was reclaimed concurrently", journalEntryId=journal_entry_id, payoutRequestId=req_id)
      return _code("ROT_RUT_RECLAIM_RACE", {"journal_entry_id": journal_entry_id, "request_id": req_id})

  # Reopen every invoice for its refused share, one atomic, idempotent leg each. A failure is retryable: the voucher
  # stands and the resume path completes the missing legs.
  reopened: list[dict[str, Any]] = []
  for leg in legs:
    invoice = leg["invoice"]
    try:
      async with session.begin_nested():
        applied = await _apply_reclaim_invoice_rpc(session, str(leg["item"]["id"]), str(invoice["id"]), company, leg["amount"])
    except (ReclaimRpcError, DBAPIError) as apply_error:
      _log.error(
        "rot/rut reclaim booked but invoice reopen failed (retry the reclaim to resume)",
        error=repr(apply_error),
        journalEntryId=journal_entry_id,
        payoutRequestId=req_id,
        invoiceId=invoice["id"],
        reclaimedAmount=str(leg["amount"]),
      )
      return _error(apply_error, "update")
    if applied.get("applied") is not True:
      _log.warning("rot/rut reclaim leg already applied", itemId=str(leg["item"]["id"]), invoiceId=invoice["id"])
      continue
    reopened.append(
      {
        "invoice_id": invoice["id"],
        "invoice_number": invoice.get("invoice_number"),
        "reclaimed_amount": leg["amount"],
        "remaining_amount": round_ore(applied.get("remaining_amount") or 0),
        "status": applied.get("status") or invoice["status"],
      }
    )

  reclaimed_total = round_ore(sum((leg["amount"] for leg in legs), Decimal(0)))
  _log.info(
    "rot/rut refused share reclaimed",
    userId=str(user_id),
    payoutRequestId=req_id,
    journalEntryId=journal_entry_id,
    reclaimedTotal=str(reclaimed_total),
    invoiceCount=len(reopened),
  )
  return {"ok": True, "journal_entry_id": journal_entry_id, "reclaimed_total": reclaimed_total, "invoices": reopened}
