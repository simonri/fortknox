"""Supplier-invoice actions outside the booking verbs: port of src/lib/supplier-invoices/manage.ts (ported early by
purchasing.api.01 for DELETE /supplier-invoices/{id}, /uncredit and /bank-entered).

Delete: never a credit note; only registered/approved/overdue; never an invoice with a registration verifikat, a payment
row, an accrual schedule, a payment-batch row, a bank payment that left the app or a match-log row (each lookup fails
closed), never an issued self-billing invoice. Unsent bank payment drafts go with it.
Uncredit: the credit note's posted verifikat is cancelled with a storno, the credit note row is kept as 'reversed', and
the original's status and remaining amount are recomputed from its payments; a not-credited invoice is a no-op. Never once the
underlag the credit released was registered again (released_underlag.py): the purchase would be booked twice.
Bank-entered: a mark, not a payment; setting it needs a payable invoice (compare-and-set) without a signed bank payment, clearing is always allowed.
A dry run reads and checks; it writes nothing.
"""

import datetime as dt
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.accounts.ops import attempt, db_message
from api.bookkeeping import posting_port
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import CannotReverseNonPostedError, EntryAlreadyReversedError, is_bookkeeping_error
from api.bookkeeping.supplier_invoice_business_events import supplier_invoice_storno_business_event
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.errors import UNDEFINED
from api.events.bus import event_bus
from api.events.types import SupplierInvoiceUncredited, event
from api.money import round_ore, to_double
from api.public_v1 import service as public_v1
from api.supplier_invoices.attest_policy_read import load_accounting_method, load_attest_policy_on
from api.supplier_invoices.lifecycle import can_mark_supplier_invoice_bank_entered, payable_supplier_invoice_statuses, resolve_unsettled_status
from api.supplier_invoices.released_underlag import registered_again_as
from api.supplier_invoices.rows import update_rows
from api.transactions.payments import order_signed_payment

NOT_FOUND = OperationOutcome(ok=False, code="SI_NOT_FOUND")

# Lifecycle labels an unbooked, unpaid invoice can carry.
DELETABLE_STATUSES = ("registered", "approved", "overdue")


def _failed(error: BaseException | None) -> OperationOutcome:
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


def _msg(error: Any) -> str | None:
  message = get_error_message(error, context="supplier_invoice")
  return None if message is UNDEFINED else message  # type: ignore[return-value]


def _now_iso() -> str:
  """`new Date().toISOString()`."""
  return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def _first(ctx: OperationContext, sql: str, **params: Any) -> tuple[dict[str, Any] | None, Any]:
  result = await attempt(ctx.session, sql, params)
  return (pg_row(result.first) if result.first is not None else None), result.error


async def delete_supplier_invoice(ctx: OperationContext, supplier_invoice_id: str, *, dry_run: bool = False) -> OperationOutcome:
  company = str(ctx.company_id)
  existing, _ = await _first(
    ctx,
    """SELECT status, registration_journal_entry_id, is_credit_note, is_self_billed, arrival_number, supplier_invoice_number, total, currency
         FROM supplier_invoices WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)""",
    id=supplier_invoice_id,
    c=company,
  )
  if existing is None:
    return NOT_FOUND
  if existing.get("is_credit_note"):
    return OperationOutcome(ok=False, code="SI_DELETE_CREDIT_NOTE")
  # An issued self-billing invoice holds a number of our own series and a document the seller may have: correct it with
  # a credit note (crm#1367).
  if existing.get("is_self_billed"):
    return OperationOutcome(ok=False, code="SI_DELETE_SELF_BILLED")
  if existing["status"] not in DELETABLE_STATUSES:
    return OperationOutcome(ok=False, code="SI_DELETE_INVALID_STATUS", details={"currentStatus": existing["status"]})
  if existing.get("registration_journal_entry_id"):
    return OperationOutcome(ok=False, code="SI_DELETE_HAS_BOOKING", details={"reason": "registration_journal_entry"})

  payment, payment_error = await _first(
    ctx,
    "SELECT id FROM supplier_invoice_payments WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:id AS uuid) LIMIT 1",
    c=company,
    id=supplier_invoice_id,
  )
  if payment_error is not None:
    return _failed(payment_error)
  if payment is not None:
    return OperationOutcome(ok=False, code="SI_DELETE_HAS_BOOKING", details={"reason": "payments", "paymentId": payment["id"]})

  schedule, schedule_error = await _first(
    ctx,
    "SELECT id FROM accrual_schedules WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:id AS uuid) LIMIT 1",
    c=company,
    id=supplier_invoice_id,
  )
  if schedule_error is not None:
    return _failed(schedule_error)
  if schedule is not None:
    return OperationOutcome(ok=False, code="SI_DELETE_HAS_BOOKING", details={"reason": "accrual_schedule", "scheduleId": schedule["id"]})

  # supplier_payment_batch_items.supplier_invoice_id is ON DELETE RESTRICT.
  batch_item, batch_error = await _first(
    ctx,
    "SELECT id, batch_id FROM supplier_payment_batch_items WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:id AS uuid) LIMIT 1",
    c=company,
    id=supplier_invoice_id,
  )
  if batch_error is not None:
    return _failed(batch_error)
  if batch_item is not None:
    return OperationOutcome(ok=False, code="SI_DELETE_IN_PAYMENT_BATCH", details={"batchId": batch_item["batch_id"]})

  # payment_orders.supplier_invoice_id is ON DELETE RESTRICT too. An order that was ever claimed for a bank documents a
  # payment instruction and keeps the invoice; orders that never left the app go with it.
  order_result = await attempt(
    ctx.session,
    """SELECT id, submitted_at IS NOT NULL OR provider_payment_id IS NOT NULL OR batch_id IS NOT NULL
              OR status NOT IN ('draft', 'approved', 'cancelled') AS sent
         FROM payment_orders WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:id AS uuid)""",
    {"c": company, "id": supplier_invoice_id},
  )
  if order_result.error is not None:
    return _failed(order_result.error)
  order_ids = [str(order["id"]) for order in order_result.rows]
  sent_order = next((order for order in order_result.rows if order["sent"]), None)
  if sent_order is not None:
    return OperationOutcome(ok=False, code="SI_DELETE_HAS_BANK_PAYMENT", details={"paymentOrderId": str(sent_order["id"])})

  # payment_match_log is append-only (BFL 7 kap): its supplier_invoice_id is ON DELETE SET NULL and its trigger refuses
  # that UPDATE. Most of its rows carry no company_id, so it is read by this invoice's id (its company was checked).
  match_log, match_log_error = await _first(
    ctx, "SELECT id FROM payment_match_log WHERE supplier_invoice_id = CAST(:id AS uuid) LIMIT 1", id=supplier_invoice_id
  )
  if match_log_error is not None:
    return _failed(match_log_error)
  if match_log is not None:
    return OperationOutcome(ok=False, code="SI_DELETE_HAS_MATCH_HISTORY")

  if dry_run:
    what = f", its rows and {len(order_ids)} unsent bank payment draft(s)" if order_ids else " and its rows"
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "supplier_invoice_id": supplier_invoice_id,
        "arrival_number": existing.get("arrival_number"),
        "supplier_invoice_number": existing.get("supplier_invoice_number"),
        "status": existing["status"],
        "total": existing.get("total"),
        "currency": existing.get("currency"),
        "will": f"delete the unbooked supplier invoice{what}; no verifikat exists, so nothing in the books changes",
      },
    )

  # One savepoint, so a refused invoice delete keeps its unsent bank payment drafts too.
  try:
    async with ctx.session.begin_nested():
      if order_ids:
        await ctx.session.execute(
          text("DELETE FROM payment_orders WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:id AS uuid) AND id = ANY(CAST(:ids AS uuid[]))"),
          {"c": company, "id": supplier_invoice_id, "ids": order_ids},
        )
      # The rows go with the invoice in this one statement (ON DELETE CASCADE).
      await ctx.session.execute(
        text("DELETE FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), {"id": supplier_invoice_id, "c": company}
      )
  except DBAPIError as error:
    # A match-log row written after the check above.
    if "audit log entries cannot be modified or deleted" in db_message(error).lower():
      return OperationOutcome(ok=False, code="SI_DELETE_HAS_MATCH_HISTORY")
    ctx.log.error("supplier invoice delete failed", error=db_message(error), supplierInvoiceId=supplier_invoice_id)  # noqa: TRY400 -- the TS logged the error object
    return _failed(error)
  return OperationOutcome(ok=True, data={"supplier_invoice_id": supplier_invoice_id, "deleted": True})


def restored_after_uncredit(original: Mapping[str, Any], payments: Sequence[Mapping[str, Any]], now: dt.datetime | None = None) -> dict[str, Any]:
  """The status and remaining amount the original returns to once its credit is undone, from what is paid. Pure.

  With nothing paid it rests where resolve_unsettled_status puts it: the attest mark (approved_at) decides 'approved',
  never the registration verifikat, which is posted before attest (crm#2165)."""
  acc = 0.0
  for p in payments:
    acc += to_double(p.get("amount") or 0)
  paid_sum = to_double(round_ore(acc))
  total = to_double(original.get("total") or 0)
  remaining = round_ore(total - paid_sum)

  if paid_sum >= total and total > 0:
    status = "paid"
  elif paid_sum > 0:
    status = "partially_paid"
  else:
    status = resolve_unsettled_status(
      {"due_date": original.get("due_date"), "remaining_amount": remaining, "approved_at": original.get("approved_at")}, today_iso_stockholm(now)
    )
  return {"status": status, "remaining_amount": remaining}


async def _registered_again_refusal(ctx: OperationContext, original: Mapping[str, Any]) -> OperationOutcome | None:
  """SI_UNCREDIT_REGISTERED_AGAIN while something else books the credited invoice's underlag (a live invoice or verifikat,
  the details name it); fails closed."""
  try:
    async with ctx.session.begin_nested():
      registered_again = await registered_again_as(ctx.session, ctx.company_id, original)
  except Exception as err:
    return _failed(err)
  return OperationOutcome(ok=False, code="SI_UNCREDIT_REGISTERED_AGAIN", details=dict(registered_again)) if registered_again else None


async def _registered_again_after_restore(ctx: OperationContext, original: Mapping[str, Any]) -> None:
  """A registration of the same underlag that slipped in between the last check and the restore leaves two live invoices
  for one purchase. The storno is posted, so it is logged with both ids, for a person to credit one of them."""
  try:
    async with ctx.session.begin_nested():
      registered_again = await registered_again_as(ctx.session, ctx.company_id, original)
  except Exception as err:
    ctx.log.warning("uncredit: the check after the restore could not run", supplierInvoiceId=original["id"], reason=db_message(err))
    return
  if registered_again:
    ctx.log.error(
      "uncredit: the underlag was registered again while the credit was undone",
      error="two live invoices for one underlag",
      supplierInvoiceId=original["id"],
      registeredAgainAs=registered_again,
    )


async def uncredit_supplier_invoice(ctx: OperationContext, supplier_invoice_id: str, *, dry_run: bool = False) -> OperationOutcome:
  company = str(ctx.company_id)
  original, fetch_error = await _first(
    ctx,
    """SELECT si.*, COALESCE((SELECT json_agg(p) FROM supplier_invoice_payments p
                              WHERE p.supplier_invoice_id = si.id AND p.company_id = si.company_id), '[]'::json) AS payments
         FROM supplier_invoices si WHERE si.id = CAST(CAST(:id AS text) AS uuid) AND si.company_id = CAST(:c AS uuid)""",
    id=supplier_invoice_id,
    c=company,
  )
  if fetch_error is not None or original is None:
    return NOT_FOUND

  # A credit is undone on the original, never on the credit note, which rests at 'credited' too. Refused before any other
  # read, so the dry run and every door answer the same; the details say where to go instead.
  if original.get("is_credit_note"):
    return OperationOutcome(
      ok=False,
      code="SI_UNCREDIT_CREDIT_NOTE",
      details={"credit_note_id": original["id"], "credit_note_status": original["status"], "credited_invoice_id": original.get("credited_invoice_id")},
    )

  # Idempotent no-op for an invoice that is not credited.
  if original["status"] != "credited":
    if dry_run:
      return OperationOutcome(
        ok=True,
        dry_run=True,
        preview={"supplier_invoice_id": original["id"], "status": original["status"], "changed": False, "will": "change nothing: the invoice is not credited"},
      )
    return OperationOutcome(ok=True, data={"supplier_invoice": original, "reversal_entry_id": None, "changed": False, "reversed_credit_note_id": None})

  # Asked here, so the dry run refuses too, and again right before the storno.
  if (refusal := await _registered_again_refusal(ctx, original)) is not None:
    return refusal

  # Only the live (non-reversed) credit note counts.
  credit_note, _ = await _first(
    ctx,
    """SELECT id, registration_journal_entry_id FROM supplier_invoices
        WHERE company_id = CAST(:c AS uuid) AND credited_invoice_id = CAST(:id AS uuid) AND is_credit_note = true AND status <> 'reversed'""",
    c=company,
    id=supplier_invoice_id,
  )

  payments = original.get("payments") or []
  restored = restored_after_uncredit(original, payments)

  if dry_run:
    posts_storno = False
    credit_entry: dict[str, Any] | None = None
    if credit_note and credit_note.get("registration_journal_entry_id"):
      entry, _ = await _first(
        ctx,
        "SELECT status, entry_date, voucher_series, voucher_number FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        id=str(credit_note["registration_journal_entry_id"]),
        c=company,
      )
      if entry and entry.get("status") == "posted":
        verdict = await public_v1.check_period_lock(ctx.session, ctx.company_id, entry["entry_date"])
        if verdict.get("locked"):
          details: dict[str, Any] = {"reason": verdict.get("reason")}
          if verdict.get("fiscal_period_id"):
            details["fiscal_period_id"] = verdict["fiscal_period_id"]
          details["entry_date"] = entry["entry_date"]
          return OperationOutcome(ok=False, code="PERIOD_LOCKED", details=details)
        posts_storno = True
        credit_entry = {
          "entry_date": entry["entry_date"],
          "voucher": format_voucher(entry) if entry.get("voucher_number") else None,
        }
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "supplier_invoice_id": original["id"],
        "arrival_number": original.get("arrival_number"),
        "supplier_invoice_number": original.get("supplier_invoice_number"),
        "changed": True,
        "credit_note_id": credit_note["id"] if credit_note else None,
        "credit_journal_entry_id": (credit_note or {}).get("registration_journal_entry_id"),
        "credit_voucher": (credit_entry or {}).get("voucher"),
        "posts_storno": posts_storno,
        "storno_date": (credit_entry or {}).get("entry_date"),
        "restored_status": restored["status"],
        "remaining_amount": restored["remaining_amount"],
        "will": (
          "post a storno cancelling the credit note's verifikat, mark the credit note reversed (kept for the archive) and restore the invoice"
          if posts_storno
          else "mark the credit note reversed (kept for the archive) and restore the invoice; no verifikat to cancel"
        ),
      },
    )

  # The last read before the first write: a registration of the underlag that landed since the check above still stops
  # the undo. Nothing locks across the two requests; one that lands after this read is logged below.
  if (refusal := await _registered_again_refusal(ctx, original)) is not None:
    return refusal

  reversal_entry_id: str | None = None
  if credit_note and credit_note.get("registration_journal_entry_id"):
    credit_note_id = str(credit_note["id"])
    try:
      # Through the posting port: while POSTING_EVENTS is on, the storno records ledger.storno of the credit note, dated
      # the day it is undone.
      async with ctx.session.begin_nested():
        reversal = await posting_port.reverse_journal_entry(
          ctx.session,
          company,
          ctx.user_id,
          entry_id=str(credit_note["registration_journal_entry_id"]),
          event=lambda: supplier_invoice_storno_business_event(credit_note_id, today_iso_stockholm(), link_basis_columns("user_created")),
        )
      reversal_entry_id = str(reversal["id"])
    except (CannotReverseNonPostedError, EntryAlreadyReversedError):
      pass  # already reversed (by hand or a concurrent uncredit): continue with the row cleanup
    except Exception as err:
      if is_bookkeeping_error(err):
        return OperationOutcome(ok=False, code="SI_UNCREDIT_FAILED", error=err)
      # Period lock and similar trigger errors: the Swedish sentence says why.
      return OperationOutcome(ok=False, code="SI_UNCREDIT_FAILED", message_sv=_msg(err))

  if credit_note:
    # Soft-delete: the credit row and its items are kept; the partial unique index excludes status='reversed'.
    marked = await update_rows(
      ctx.session,
      "supplier_invoices",
      {"status": "reversed", "reversed_at": _now_iso()},
      "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": str(credit_note["id"]), "c": company},
    )
    if marked.error is not None:
      ctx.log.error("uncredit: marking the credit note reversed failed", error=db_message(marked.error), supplierInvoiceId=supplier_invoice_id)
      return OperationOutcome(ok=False, code="SI_UNCREDIT_FAILED", message_sv=_msg(marked.error), details={"reversal_entry_id": reversal_entry_id})

  updated_result = await update_rows(
    ctx.session,
    "supplier_invoices",
    {"status": restored["status"], "remaining_amount": restored["remaining_amount"]},
    "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": supplier_invoice_id, "c": company},
  )
  if updated_result.error is not None or updated_result.first is None:
    ctx.log.error(
      "uncredit: restoring the original failed", error=db_message(updated_result.error) if updated_result.error else None, supplierInvoiceId=supplier_invoice_id
    )
    return OperationOutcome(
      ok=False,
      code="SI_UNCREDIT_FAILED",
      message_sv=_msg(updated_result.error) if updated_result.error is not None else None,
      details={"reversal_entry_id": reversal_entry_id},
    )
  updated = pg_row(updated_result.first)
  await _registered_again_after_restore(ctx, original)

  try:
    await event_bus.emit(
      event(
        SupplierInvoiceUncredited(
          supplier_invoice=updated,
          reversed_credit_note_id=str(credit_note["id"]) if credit_note else "",
          reversal_entry_id=reversal_entry_id,
          company_id=company,
          user_id=str(ctx.user_id),
        )
      ),
      session=ctx.session,
    )
  except Exception:
    pass  # non-blocking

  return OperationOutcome(
    ok=True,
    data={
      "supplier_invoice": updated,
      "reversal_entry_id": reversal_entry_id,
      "changed": True,
      "reversed_credit_note_id": str(credit_note["id"]) if credit_note else None,
    },
  )


async def set_supplier_invoice_bank_entered(ctx: OperationContext, supplier_invoice_id: str, entered: bool, *, dry_run: bool = False) -> OperationOutcome:
  company = str(ctx.company_id)
  invoice, _ = await _first(
    ctx,
    "SELECT id, status, is_credit_note, bank_entered_at FROM supplier_invoices WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
    id=supplier_invoice_id,
    c=company,
  )
  if invoice is None:
    return NOT_FOUND

  # Whether a registered invoice is payable depends on the company's attest step (crm#1141); every other status answers
  # the same for every company, so the method and the policy are read only when they decide. Unread, they answer as the
  # attest step does, so the compare-and-set keeps any other status out of 'registered'.
  accounting_method: str | None = None
  attest_policy_on = True
  if entered and invoice["status"] == "registered":
    try:
      accounting_method = await load_accounting_method(ctx.session, company)
      attest_policy_on = await load_attest_policy_on(ctx.session, company)
    except DBAPIError as error:
      return _failed(error)
  if entered and not can_mark_supplier_invoice_bank_entered(invoice, accounting_method, attest_policy_on):
    return OperationOutcome(ok=False, code="SI_BANK_ENTERED_NOT_PAYABLE", details={"currentStatus": invoice["status"]})
  # Typing the payment into the internet bank by hand beside a bank payment signed for the same invoice pays the
  # supplier twice (crm#1243).
  if entered and (signed := await order_signed_payment.find_signed_bank_payment(ctx.session, company, supplier_invoice_id)) is not None:
    return OperationOutcome(ok=False, code="SI_BANK_PAYMENT_UNDER_WAY", details=order_signed_payment.signed_bank_payment_details(signed))

  # Marking an already-marked invoice keeps the first timestamp; clearing is allowed in any status.
  current = invoice.get("bank_entered_at")
  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "supplier_invoice_id": invoice["id"],
        "status": invoice["status"],
        "entered": entered,
        "bank_entered_at_before": current,
        "changed": current is None if entered else current is not None,
      },
    )

  bank_entered_at = (current or _now_iso()) if entered else None
  where = "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"
  params: dict[str, Any] = {"id": supplier_invoice_id, "c": company}
  if entered:
    # Compare-and-set on the eligibility just read.
    where += " AND status = ANY(:statuses) AND is_credit_note = false"
    params["statuses"] = list(payable_supplier_invoice_statuses(accounting_method, attest_policy_on))
  result = await update_rows(ctx.session, "supplier_invoices", {"bank_entered_at": bank_entered_at}, where, params, returning="id, bank_entered_at")
  if result.error is not None:
    ctx.log.error("supplier_invoices bank_entered_at update failed", error=db_message(result.error))
    return _failed(result.error)
  if result.first is None:
    return OperationOutcome(ok=False, code="SI_BANK_ENTERED_NOT_PAYABLE", details={"reason": "race"})
  return OperationOutcome(ok=True, data=pg_row(result.first))
