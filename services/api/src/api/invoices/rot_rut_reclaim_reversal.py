"""Business-state mirror of a reversed rot_rut_reclaim voucher (port of src/lib/invoices/rot-rut-reclaim-reversal.ts,
with the revert_rot_rut_reclaim_invoice RPC ported in here).

The reclaim (api.invoices.rot_rut_reclaim) moves Skatteverkets refused share from 1513 onto the customer (1510) and
reopens the invoices for it. When that voucher is reversed (booked on the wrong date, or Skatteverket granted the share
on omprövning), the GL is restored by the storno but the invoice rows and the begäran would still say "reclaimed": the
invoice open for a share nobody owes, the begäran unreclaimable forever (ROT_RUT_RECLAIM_ALREADY_DONE), the file blocker
DEDUCTION_RECLAIMED stuck. Called from reverse_entry() next to the payment sync.

Every leg is one atomic, idempotent revert (revert_rot_rut_reclaim_invoice): the item marker (reclaimed_amount) is the
amount handed back and is cleared in the same savepoint as the invoice row, so a re-run after a failure reverts only
the legs still carrying a marker. The request's reclaim_journal_entry_id is cleared LAST and only when every leg
succeeded, so a later run can still find the begäran by the reversed voucher and finish the job.

A customer payment that already covered the reclaimed share is NOT undone (that voucher stands): the invoice then reads
paid with an over-collected 1510, which is the honest state of the ledger after that sequence.

Every step runs in a savepoint and a failure is logged, never raised: the reversal it follows has already happened.
"""

from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.customers.rot_rut_outstanding import rot_rut_customer_outstanding

_log = structlog.get_logger("invoices/rot-rut-reclaim-reversal")


class RevertRpcError(Exception):
  """A RAISE inside revert_rot_rut_reclaim_invoice (PostgREST's P0001 error): its message."""

  code = "P0001"


async def revert_rot_rut_reclaim_invoice(session: AsyncSession, item_id: Any, invoice_id: Any, company_id: Any) -> dict[str, Any]:
  """revert_rot_rut_reclaim_invoice (20260907160400): lock the item and invoice, hand the item's reclaimed_amount back
  off the invoice's deduction_reclaimed_total, re-derive remaining_amount and status, clear the marker. An item without
  a marker is an idempotent no-op ({reverted: False})."""
  item = (
    (
      await session.execute(
        text("SELECT * FROM rot_rut_payout_request_items WHERE id = CAST(:i AS uuid) AND invoice_id = CAST(:inv AS uuid) FOR UPDATE"),
        {"i": str(item_id), "inv": str(invoice_id)},
      )
    )
    .mappings()
    .first()
  )
  if item is None:
    raise RevertRpcError(f"revert_rot_rut_reclaim_invoice: item {item_id} not found for invoice {invoice_id}")
  if item["reclaimed_amount"] is None:
    return {"reverted": False}
  request_found = (
    await session.execute(
      text("SELECT 1 FROM rot_rut_payout_requests WHERE id = :r AND company_id = CAST(:c AS uuid)"), {"r": item["request_id"], "c": str(company_id)}
    )
  ).first()
  if request_found is None:
    raise RevertRpcError(f"revert_rot_rut_reclaim_invoice: request for item {item_id} not found in company {company_id}")

  invoice = (
    (
      await session.execute(
        text("SELECT *, stockholm_today() AS today FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"),
        {"i": str(invoice_id), "c": str(company_id)},
      )
    )
    .mappings()
    .first()
  )
  if invoice is None:
    raise RevertRpcError(f"revert_rot_rut_reclaim_invoice: invoice {invoice_id} not found in company {company_id}")

  reclaimed = max(Decimal(0), (invoice["deduction_reclaimed_total"] or Decimal(0)) - item["reclaimed_amount"])
  paid = invoice["paid_amount"] or Decimal(0)
  remaining = rot_rut_customer_outstanding(invoice["total"], paid, invoice["deduction_total"], reclaimed)
  status = invoice["status"]
  if invoice["status"] in ("sent", "overdue", "partially_paid", "paid"):
    if remaining <= 0 and paid > 0:
      status = "paid"
    elif paid > 0:
      status = "partially_paid"
    elif invoice["due_date"] is not None and invoice["due_date"] < invoice["today"]:
      status = "overdue"
    else:
      status = "sent"

  await session.execute(text("UPDATE rot_rut_payout_request_items SET reclaimed_amount = NULL WHERE id = CAST(:i AS uuid)"), {"i": str(item_id)})
  await session.execute(
    text("""
      UPDATE invoices SET deduction_reclaimed_total = :rc, remaining_amount = :rem, status = :s
       WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)
    """),
    {"rc": reclaimed, "rem": remaining, "s": status, "i": str(invoice_id), "c": str(company_id)},
  )
  return {"reverted": True, "remaining_amount": remaining, "status": status}


async def sync_rot_rut_reclaim_after_reversal(session: AsyncSession, company_id: Any, reclaim_journal_entry_id: Any) -> None:
  """After the rot_rut_reclaim voucher `reclaim_journal_entry_id` is reversed: revert every reclaimed leg of its begäran,
  then free the begäran (reclaim_journal_entry_id and reclaimed_at cleared). A failed leg keeps the request link for a
  retry."""
  entry_id = str(reclaim_journal_entry_id)
  try:
    async with session.begin_nested():
      request_id = (
        await session.execute(
          text("SELECT id FROM rot_rut_payout_requests WHERE company_id = CAST(:c AS uuid) AND reclaim_journal_entry_id = CAST(:je AS uuid)"),
          {"c": str(company_id), "je": entry_id},
        )
      ).scalar_one_or_none()
  except Exception as e:
    _log.error("reclaim reversal: failed to find the begäran", error=repr(e), reclaimJournalEntryId=entry_id)
    return
  if request_id is None:
    return

  try:
    async with session.begin_nested():
      items = (
        (
          await session.execute(
            text("SELECT id, invoice_id, reclaimed_amount FROM rot_rut_payout_request_items WHERE request_id = :r"),
            {"r": request_id},
          )
        )
        .mappings()
        .all()
      )
  except Exception as e:
    _log.error("reclaim reversal: failed to load items", error=repr(e), payoutRequestId=str(request_id))
    return

  for item in items:
    if item["reclaimed_amount"] is None:
      continue
    try:
      async with session.begin_nested():
        await revert_rot_rut_reclaim_invoice(session, item["id"], item["invoice_id"], company_id)
    except Exception as e:
      # Keep the request link: the next reversal sync (or a support re-run) finds the begäran by the reversed voucher
      # and completes this leg.
      _log.error(
        "reclaim reversal: invoice leg failed, request link kept for retry",
        error=repr(e),
        invoiceId=str(item["invoice_id"]),
        itemId=str(item["id"]),
        payoutRequestId=str(request_id),
        reclaimJournalEntryId=entry_id,
      )
      return

  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          UPDATE rot_rut_payout_requests SET reclaim_journal_entry_id = NULL, reclaimed_at = NULL
           WHERE company_id = CAST(:c AS uuid) AND id = :r AND reclaim_journal_entry_id = CAST(:je AS uuid)
        """),
        {"c": str(company_id), "r": request_id, "je": entry_id},
      )
  except Exception as e:
    _log.error("reclaim reversal: request reset failed", error=repr(e), payoutRequestId=str(request_id))
    return

  _log.info("rot/rut reclaim reversed: invoices closed again", payoutRequestId=str(request_id), reclaimJournalEntryId=entry_id)
