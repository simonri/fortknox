"""src/lib/invoices/settle-invoice-payment.ts (ported early by invoicing.api.01): the core "apply a payment to an
invoice" operation, shared by mark-paid and the Stripe payment sync:

  1. plan_invoice_payment_for_lines: ledger math + overpayment guard, before any voucher number is burnt
  2. journal entry: custom lines | cash entry (kontantmetoden, unbooked) | payment entry (clears 1510), fail-closed
     for real invoices
  3. invoice_payments row (the AR sub-ledger, the only source of the payment DATE)
  4. CAS-guarded invoice status update; a lost race or failed update cancels the just-posted voucher and removes the
     payment row so GL and sub-ledger never diverge
  5. invoice.paid when the invoice is now fully paid (best-effort)

The result is {"ok": True, newStatus, newPaidAmount, newRemaining, journalEntryId, paidAt} or {"ok": False, "code",
"details" | "error"}, the TS's discriminated union with its keys.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, invoice_entries
from api.bookkeeping.booking_mode import cash_partial_block_reason
from api.bookkeeping.cancel_orphaned_entry import cancel_orphaned_payment_entry
from api.bookkeeping.propose_payment_lines import resolve_invoice_payment_source_type
from api.bookkeeping.service import is_bookkeeping_error
from api.invoices.apply_invoice_payment import plan_invoice_payment_for_lines
from api.invoices.clear_settled import clear_settled_invoice_suggestions
from api.invoices.invoice_payment_row import record_invoice_payment_row, remove_invoice_payment_row
from api.invoices.paid_events import emit_invoice_paid_if_settled, paid_at_from_date
from api.money import from_double, js_math_round, to_double


def _customer_name(invoice: Mapping[str, Any]) -> str | None:
  customer = invoice.get("customer")
  return customer.get("name") if isinstance(customer, Mapping) and customer.get("name") else None


async def settle_invoice_payment(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  *,
  invoice: Mapping[str, Any],
  payment_amount_in_invoice_currency: Any,
  payment_date: str,
  accounting_method: str,
  entity_type: str,
  exchange_rate_difference: Any = None,
  custom_lines: Sequence[Mapping[str, Any]] | None = None,
  settlement_account_number: str | None = None,
) -> dict[str, Any]:
  if invoice.get("credited_invoice_id"):
    return {"ok": False, "code": "INVOICE_PAID_NOT_PAYABLE", "details": {"reason": "credit_note"}}

  # Drive the JE shape from the invoice's booking state, not from the current accounting_method: an invoice booked at
  # send must clear 1510; only a never-booked kontantmetoden invoice recognises revenue + VAT here.
  invoice_already_booked = bool(invoice.get("journal_entry_id"))
  use_cash_entry = not invoice_already_booked and accounting_method == "cash"

  payment = plan_invoice_payment_for_lines(invoice, payment_amount_in_invoice_currency, custom_lines, invoice.get("currency"))
  if not payment["ok"]:
    return {"ok": False, "code": "MATCH_AMOUNT_EXCEEDS_REMAINING", "details": payment["details"]}
  plan = payment["plan"]
  new_paid_amount, new_remaining, new_status = plan["newPaidAmount"], plan["newRemaining"], plan["newStatus"]
  paid_at = paid_at_from_date(payment_date) if new_status == "paid" else None

  is_real_invoice = not invoice.get("document_type") or invoice.get("document_type") == "invoice"

  cash_block = cash_partial_block_reason(
    invoice_already_booked=invoice_already_booked,
    accounting_method=accounting_method,
    prior_paid_amount=invoice.get("paid_amount"),
    pays_remaining_in_full=new_status == "paid",
  )
  if is_real_invoice and cash_block:
    return {
      "ok": False,
      "code": "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED",
      "details": {
        "reason": cash_block,
        "payment_amount": payment_amount_in_invoice_currency,
        "paid_amount": invoice.get("paid_amount") if invoice.get("paid_amount") is not None else 0,
        "invoice_total": invoice.get("total"),
      },
    }

  journal_entry_id: str | None = None
  customer_name = _customer_name(invoice)

  if is_real_invoice:
    try:
      if custom_lines is not None:
        total_debit = 0.0
        total_credit = 0.0
        for line in custom_lines:
          total_debit = total_debit + to_double(line["debit_amount"])
        for line in custom_lines:
          total_credit = total_credit + to_double(line["credit_amount"])
        if js_math_round((total_debit - total_credit) * 100) != 0 or total_debit <= 0:
          return {
            "ok": False,
            "code": "INVOICE_PAID_LINES_UNBALANCED",
            "details": {"totalDebit": from_double(total_debit), "totalCredit": from_double(total_credit)},
          }

        fiscal_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
        if not fiscal_period_id:
          return {"ok": False, "code": "INVOICE_PAID_NO_FISCAL_PERIOD", "details": {"paymentDate": payment_date}}
        source_type = resolve_invoice_payment_source_type(
          invoice_already_booked=invoice_already_booked,
          # Settings store a raw string; anything but 'cash' books as accrual, matching use_cash_entry.
          accounting_method="cash" if accounting_method == "cash" else "accrual",
        )
        number = invoice.get("invoice_number")
        entry_input = {
          "fiscal_period_id": fiscal_period_id,
          "entry_date": payment_date,
          "description": f"Inbetalning kundfaktura {number}, {customer_name}" if customer_name else f"Inbetalning kundfaktura {number}",
          "source_type": source_type,
          "source_id": str(invoice["id"]),
          "lines": [dict(line) for line in custom_lines],
        }
        journal_entry = await engine.create_journal_entry(session, company_id, user_id, entry_input)
        journal_entry_id = _entry_id(journal_entry)
      elif use_cash_entry:
        journal_entry = await invoice_entries.create_invoice_cash_entry(
          session, company_id, user_id, dict(invoice), payment_date, entity_type, customer_name, settlement_account_number or "1930"
        )
        journal_entry_id = _entry_id(journal_entry)
      else:
        journal_entry = await invoice_entries.create_invoice_payment_journal_entry(
          session, company_id, user_id, dict(invoice), payment_date, exchange_rate_difference, customer_name, None, settlement_account_number or "1930"
        )
        journal_entry_id = _entry_id(journal_entry)
    except Exception as err:
      if is_bookkeeping_error(err):
        return {"ok": False, "code": "BOOKKEEPING_ERROR", "error": err}
      return {"ok": False, "code": "INVOICE_PAID_BOOK_FAILED", "details": {"reason": str(err) if isinstance(err, Exception) else "unknown"}}

    # Fail closed: a real invoice must produce a payment voucher (a helper that returned None, e.g. a closed period).
    if not journal_entry_id:
      return {"ok": False, "code": "INVOICE_PAID_BOOK_FAILED", "details": {"reason": "no_journal_entry_created"}}

  payment_row_id: str | None = None
  if is_real_invoice:
    recorded = await record_invoice_payment_row(
      session,
      {
        "userId": str(user_id),
        "companyId": str(company_id),
        "invoice": invoice,
        "paymentDate": payment_date,
        "newPaidAmount": new_paid_amount,
        "journalEntryId": journal_entry_id,
      },
    )
    if not recorded["ok"]:
      if journal_entry_id:
        await cancel_orphaned_payment_entry(
          session, company_id, user_id, journal_entry_id, "Automatiskt makulerad: betalningsraden kunde inte sparas efter bokförd betalning"
        )
      return {"ok": False, "code": "INVOICE_PAID_BOOK_FAILED", "details": {"reason": "payment_row_insert_failed", "error": recorded["error"]}}
    payment_row_id = recorded["id"]

  # CAS guard: only update while the status is still payable.
  set_paid_at = ", paid_at = CAST(CAST(:paid_at AS text) AS timestamptz)" if paid_at else ""
  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text(f"""
            UPDATE invoices SET status = :status, paid_amount = :paid, remaining_amount = :remaining{set_paid_at}
             WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status IN ('sent', 'overdue', 'partially_paid')
            RETURNING id
          """),
          {"status": new_status, "paid": new_paid_amount, "remaining": new_remaining, "paid_at": paid_at, "id": str(invoice["id"]), "c": str(company_id)},
        )
      ).all()
  except DBAPIError as update_error:
    # The voucher already posted but the invoice row did not flip: cancel the orphan so the GL does not diverge.
    await remove_invoice_payment_row(session, company_id, payment_row_id)
    if journal_entry_id:
      await cancel_orphaned_payment_entry(
        session, company_id, user_id, journal_entry_id, "Automatiskt makulerad: fakturauppdatering misslyckades efter bokförd betalning"
      )
    return {"ok": False, "code": "UPDATE_FAILED", "error": update_error}

  if not updated:
    # Status changed between read and write (concurrent settle): cancel the orphaned payment voucher.
    await remove_invoice_payment_row(session, company_id, payment_row_id)
    if journal_entry_id:
      await cancel_orphaned_payment_entry(
        session, company_id, user_id, journal_entry_id, "Automatiskt makulerad: dubblettbokning förhindrad av samtidighetsskydd"
      )
    return {"ok": False, "code": "INVOICE_PAID_RACE"}

  # Fully settled: retire every transaction's suggestion pointer at this invoice (no exceptTransactionId).
  if new_status == "paid":
    await clear_settled_invoice_suggestions(session, company_id, "invoice", str(invoice["id"]))

  await emit_invoice_paid_if_settled(
    session,
    {
      "newStatus": new_status,
      "invoice": {
        **invoice,
        "status": new_status,
        "paid_amount": new_paid_amount,
        "remaining_amount": new_remaining,
        "paid_at": paid_at if paid_at is not None else invoice.get("paid_at"),
      },
      "companyId": str(company_id),
      "userId": str(user_id),
      "paymentAmount": payment_amount_in_invoice_currency,
      "paymentDate": payment_date,
    },
  )

  return {
    "ok": True,
    "newStatus": new_status,
    "newPaidAmount": new_paid_amount,
    "newRemaining": new_remaining,
    "journalEntryId": journal_entry_id,
    "paidAt": paid_at,
  }


def _entry_id(entry: Any) -> str | None:
  if not entry:
    return None
  entry_id = entry.get("id") if isinstance(entry, Mapping) else getattr(entry, "id", None)
  return str(entry_id) if entry_id else None
