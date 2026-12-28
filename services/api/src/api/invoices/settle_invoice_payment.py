"""src/lib/invoices/settle-invoice-payment.ts: the core "apply a payment to an invoice" operation, shared by mark-paid and
the Stripe payment sync:

  1. the sale's plan, when the company books invoices in a separate step (defer_invoice_booking) and this one has no
     verifikat yet: the Bokför step's dry run; a refusal there refuses the payment with nothing written (sale_first)
  2. plan_invoice_payment_for_lines: ledger math + overpayment guard, against what 1510 will carry; then the sale itself,
     booked by the Bokför step on its invoice date right before the payment
  3. journal entry: custom lines | cash entry (kontantmetoden, unbooked; pro rata per installment when the payment is
     partial and CASH_PARTIAL_PAYMENTS_ENABLED is set) | payment entry (clears 1510), fail-closed for real invoices
  4. invoice_payments row (the AR sub-ledger): the only source of the payment DATE (#2019)
  5. CAS-guarded invoice status update; a lost race or failed update cancels the just-posted payment voucher and removes
     the payment row so GL and sub-ledger never diverge (a sale booked in step 2 stands: it is the correct booking of a
     sent invoice either way)
  6. invoice.paid when the invoice is now fully paid (best-effort)

`settlement_account_number` routes the debit side: the bank account from resolve_invoice_settlement_account, 1686 for
PSP-balance settlements (Stripe) where the money reaches the bank only with the later payout.

Whether the document can be paid at all is invoice_payable_refusal's answer, asked first here so no door can skip it. The
callers keep fetching the invoice, request parsing, the duplicate-payment guard (a UX advisory the Stripe sync skips) and
mapping the result. A door that overrode that guard says so (duplicate_guard_bypass), and the override is recorded here,
naming the voucher it produced.

The result is {"ok": True, newStatus, newPaidAmount, newRemaining, journalEntryId, paidAt, saleJournalEntryId, warnings}
or {"ok": False, "code", "details" | "error" | "refusal"}, the TS's discriminated union with its keys. SALE_FIRST_REFUSED
carries `refusal` (SaleFirstRefusal): the sale this payment must book first was refused; nothing was written.
"""

from collections.abc import Mapping, Sequence
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, invoice_entries, posting_port
from api.bookkeeping.booking_mode import cash_partial_block_reason
from api.bookkeeping.cancel_orphaned_entry import cancel_orphaned_payment_entry
from api.bookkeeping.invoice_business_events import InvoicePaymentLineFacts, InvoicePaymentPostingContext, invoice_payment_business_event
from api.bookkeeping.invoice_lines import build_invoice_cash_partial_lines
from api.bookkeeping.ledger_carried_sek import carried_sek_of
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.link_stamp import LinkBasisInput, link_basis_columns_for
from api.bookkeeping.propose_payment_lines import resolve_invoice_payment_source_type
from api.bookkeeping.service import is_bookkeeping_error
from api.common.port_stub import PortStub
from api.common.switches.cash_partial_payments_switch import cash_partial_payments_enabled
from api.currency.currency_utils import is_kronor_currency
from api.invoices import sale_first
from api.invoices.apply_invoice_payment import plan_invoice_payment_for_lines
from api.invoices.clear_settled import clear_settled_invoice_suggestions
from api.invoices.customer_loss_doubtful import release_doubtful_reserve_after_change
from api.invoices.duplicate_guard_history import record_invoice_duplicate_guard_bypass
from api.invoices.invoice_payable import invoice_payable_refusal
from api.invoices.invoice_payment_row import record_invoice_payment_row, remove_invoice_payment_row
from api.invoices.matchable_statuses import MATCHABLE_INVOICE_STATUSES
from api.invoices.paid_events import emit_invoice_paid_if_settled, paid_at_from_date
from api.money import ORE_TOLERANCE, equal_ore, is_zero_ore, round_ore, to_double

_log = structlog.get_logger("settle-invoice-payment")


def _customer_name(invoice: Mapping[str, Any]) -> str | None:
  customer = invoice.get("customer")
  return customer.get("name") if isinstance(customer, Mapping) and customer.get("name") else None


def _settlement_link_basis(payment_source: str | None, external_ref: str | None) -> LinkBasisInput:
  """Why a settled payment is linked to its invoice. "Markera som betald" creates the payment voucher from a person's
  statement that the invoice is paid; a payment sync (Stripe) or the collections provider's settlement creates it without
  anyone choosing the pair, and names its reference."""
  reference = {"reference": external_ref[:200]} if external_ref else {}
  if payment_source in ("stripe", "collections"):
    return {"basis": "system_derived", "evidence": {"source_system": payment_source, **reference}}
  if external_ref:
    return {"basis": "user_created", "evidence": reference}
  return {"basis": "user_created"}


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
  settlement_account_number: str,
  exchange_rate_difference: Any = None,
  custom_lines: Sequence[Mapping[str, Any]] | None = None,
  payment_source: str | None = None,
  external_ref: str | None = None,
  duplicate_guard_bypass: Mapping[str, Any] | None = None,
  recognize_sale_at_payment: bool = False,
) -> dict[str, Any]:
  """`payment_source` is where the payment came from (invoice_payments.source) and `external_ref` its reference there.
  `duplicate_guard_bypass` is who overrode the duplicate-payment guard on this full settlement (BFNAR 2013:2 p. 9.16);
  None when the guard ran, or never applied. `recognize_sale_at_payment` is the kontantfaktura (crm#1281): paid at issue,
  so the sale and the payment are one verifikat whatever the accounting method, full amount only; ignored once the invoice
  is booked."""
  not_payable = await invoice_payable_refusal(session, company_id, invoice, payment_date)
  if not_payable:
    return {"ok": False, **not_payable}

  # Drive the JE shape from the invoice's booking state, not from the current accounting_method: an invoice booked at
  # send must clear 1510; only a never-booked kontantmetoden invoice recognises revenue + VAT here.
  invoice_already_booked = bool(invoice.get("journal_entry_id"))
  use_cash_entry = not invoice_already_booked and (accounting_method == "cash" or recognize_sale_at_payment)
  # A kontantfaktura books the sale at payment like kontantmetoden, so the full-amount guard and the voucher series
  # follow that shape too.
  booking_method = "cash" if use_cash_entry else accounting_method
  is_real_invoice = not invoice.get("document_type") or invoice.get("document_type") == "invoice"

  # An invoice sent without its verifikat is booked first, then paid against the 1510 it debits. Edited rows that book the
  # revenue themselves carry the sale already (clears_receivable), and so does the generated cash entry: booking the sale
  # first would double the revenue and the utgående moms.
  payment_books_sale = not sale_first.clears_receivable(custom_lines) if custom_lines is not None else use_cash_entry
  sale_ctx = sale_first.SaleFirstContext(session, company_id, user_id, _log.bind(companyId=str(company_id), invoiceId=str(invoice["id"])))
  sale_plan = sale_first.SALE_FIRST_NOT_REQUIRED
  if is_real_invoice and not payment_books_sale:
    planned = await sale_first.plan_sale_before_settlement(sale_ctx, invoice, settlement_date=payment_date)
    if isinstance(planned, sale_first.SaleFirstRefusal):
      return {"ok": False, "code": "SALE_FIRST_REFUSED", "refusal": planned}
    sale_plan = planned
  # A None journal_entry_id read by the caller goes stale once a sale is booked, by this payment below or by a concurrent
  # Bokför, so it is left out and carried_sek_of asks the ledger.
  sale_on_ledger = sale_plan.required or sale_plan.booked_since
  ledger_row = {k: v for k, v in invoice.items() if k != "journal_entry_id"} if sale_on_ledger and not invoice.get("journal_entry_id") else invoice

  # Ledger math + overpayment guard, before any journal entry is created so a doomed overpayment never burns a voucher
  # number. Custom-line SEK settlements absorb a sub-krona öresavrundning residual only when the lines carry it on 3740.
  # A sale this payment books first is not on the ledger yet: its plan says what it leaves there.
  lines_carried_sek = None
  if custom_lines is not None and is_kronor_currency(invoice.get("currency")):
    if sale_plan.required:
      lines_carried_sek = sale_plan.receivable_sek
    elif invoice_already_booked or sale_on_ledger:
      try:
        async with session.begin_nested():
          lines_carried_sek = await carried_sek_of(session, company_id, "customer", ledger_row)
      except PortStub:
        raise
      except Exception as err:
        return {"ok": False, "code": "INVOICE_PAID_BOOK_FAILED", "details": {"reason": str(err)}}
  payment = plan_invoice_payment_for_lines(invoice, payment_amount_in_invoice_currency, custom_lines, invoice.get("currency"), lines_carried_sek)
  if not payment["ok"]:
    return {"ok": False, "code": payment["code"], "details": payment["details"]}
  plan = payment["plan"]
  new_paid_amount, new_remaining, new_status = plan["newPaidAmount"], plan["newRemaining"], plan["newStatus"]
  paid_at = paid_at_from_date(payment_date) if new_status == "paid" else None
  prior_paid = invoice.get("paid_amount") if invoice.get("paid_amount") is not None else 0

  # The whole-payment cash entry books the FULL invoice, so it is only right for a payment that settles a fully unpaid
  # invoice. A partial, or the completion of an earlier one, books one pro-rata installment instead; refused for what the
  # builder cannot split (custom lines, foreign currency, ROT/RUT, a remainder the plan and the builder disagree on,
  # earlier installments the ledger does not show as pro-rata ones). The rule waits for the accountant: while
  # CASH_PARTIAL_PAYMENTS_ENABLED is unset every such payment is refused as it always was. It is kontantmetoden's: a
  # kontantfaktura under faktureringsmetoden stays full amount only.
  cash_block = cash_partial_block_reason(
    invoice_already_booked=invoice_already_booked,
    accounting_method=booking_method,
    prior_paid_amount=invoice.get("paid_amount"),
    pays_remaining_in_full=new_status == "paid",
  )
  pro_rata_enabled = cash_partial_payments_enabled()
  cash_installment: dict[str, Any] | None = None
  if is_real_invoice and cash_block:

    def refuse(unsupported: str | None = None, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
      return {
        "ok": False,
        "code": "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED",
        "details": {
          "reason": cash_block,
          **({"unsupported": unsupported} if unsupported else {}),
          "payment_amount": payment_amount_in_invoice_currency,
          "paid_amount": prior_paid,
          "invoice_total": invoice.get("total"),
          **(extra or {}),
        },
      }

    if not pro_rata_enabled or accounting_method != "cash":
      return refuse()
    if custom_lines is not None:
      return refuse("custom_lines")
    installment = build_invoice_cash_partial_lines(
      invoice,
      entity_type,
      {"priorPaid": prior_paid, "amount": payment_amount_in_invoice_currency},
      _customer_name(invoice),
      settlement_account_number,
    )
    if not installment["ok"]:
      return refuse(installment["reason"])
    # The invoice reaches paid only when its installments have recognised all of it.
    if installment["settles"] != (new_status == "paid") or not equal_ore(installment["paidAfter"], new_paid_amount):
      return refuse("remaining_mismatch", {"paid_after": installment["paidAfter"], "new_paid_amount": new_paid_amount})
    if not is_zero_ore(prior_paid):
      prior = await invoice_entries.check_prior_cash_recognition(session, company_id, invoice["id"], prior_paid, installment["recognisedBefore"])
      if not prior["ok"]:
        return refuse(prior["reason"], prior.get("details"))
    cash_installment = {"description": installment["description"], "lines": installment["lines"]}

  journal_entry_id: str | None = None
  sale_journal_entry_id: str | None = None
  sale_warnings: list[dict[str, str]] = []
  customer_name = _customer_name(invoice)

  def with_sale(details: dict[str, Any]) -> dict[str, Any]:
    """A failure after the sale was booked names it: that verifikat stands."""
    return {**details, "sale_journal_entry_id": sale_journal_entry_id} if sale_journal_entry_id else details

  link_basis = _settlement_link_basis(payment_source, external_ref)

  def posting() -> InvoicePaymentPostingContext:
    return {"link_basis": link_basis_columns_for(link_basis), "settled_amount": round_ore(to_double(new_paid_amount) - to_double(prior_paid))}

  if is_real_invoice:
    # Edited rows must balance and the payment date needs an open period: both refused before the sale is booked.
    custom_lines_period_id: Any = None
    if custom_lines is not None:
      balance = line_balance(custom_lines)
      if not balance.balanced:
        return {
          "ok": False,
          "code": "INVOICE_PAID_LINES_UNBALANCED",
          "details": {"totalDebit": balance.total_debit, "totalCredit": balance.total_credit},
        }
      custom_lines_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
      if not custom_lines_period_id:
        return {"ok": False, "code": "INVOICE_PAID_NO_FISCAL_PERIOD", "details": {"paymentDate": payment_date}}

    if sale_plan.required:
      sale = await sale_first.book_sale_before_settlement(sale_ctx, sale_plan)
      if isinstance(sale, sale_first.SaleFirstRefusal):
        return {"ok": False, "code": "SALE_FIRST_REFUSED", "refusal": sale}
      if sale.booked_here:
        sale_journal_entry_id = sale.journal_entry_id
        sale_warnings = sale.warnings

    try:
      if custom_lines is not None:
        number = invoice.get("invoice_number")
        entry_input = {
          "fiscal_period_id": custom_lines_period_id,
          "entry_date": payment_date,
          "description": f"Inbetalning kundfaktura {number}, {customer_name}" if customer_name else f"Inbetalning kundfaktura {number}",
          "source_type": resolve_invoice_payment_source_type(
            invoice_already_booked=invoice_already_booked,
            # Settings store a raw string; anything but 'cash' books as accrual, matching use_cash_entry.
            accounting_method="cash" if booking_method == "cash" else "accrual",
          ),
          "source_id": str(invoice["id"]),
          "lines": [dict(line) for line in custom_lines],
        }
        # The person's own rows: no rule made them, and no payment account is named.
        journal_entry = await posting_port.post_journal_entry(
          session,
          company_id,
          user_id,
          event=lambda: invoice_payment_business_event(
            invoice, entry_input, InvoicePaymentLineFacts(payment_account=None, generated=False, bank_line=False), posting()
          ),
          input_=entry_input,
        )
      elif cash_installment:
        journal_entry = await invoice_entries.create_invoice_cash_partial_entry(
          session, company_id, user_id, invoice["id"], cash_installment, payment_date, lambda: {"invoice": invoice, "context": posting()}
        )
      elif use_cash_entry:
        journal_entry = await invoice_entries.create_invoice_cash_entry(
          session,
          company_id,
          user_id,
          dict(invoice),
          payment_date,
          entity_type,
          customer_name,
          settlement_account_number,
          None,
          None,
          posting,
          # Bokslutsmetoden's two steps for a ROT/RUT invoice; a kontantfaktura under faktureringsmetoden reports the
          # whole moms now.
          {"deferDeductionShare": accounting_method == "cash"},
        )
      else:
        # A sale booked first above is on the ledger by now (ledger_row).
        async with session.begin_nested():
          carried_sek = await carried_sek_of(session, company_id, "customer", ledger_row)
        journal_entry = await invoice_entries.create_invoice_payment_journal_entry(
          session,
          company_id,
          user_id,
          {**invoice, "carried_sek": carried_sek},
          payment_date,
          exchange_rate_difference,
          customer_name,
          None,
          settlement_account_number,
          None,
          posting,
        )
      journal_entry_id = _entry_id(journal_entry)
    except PortStub:
      raise
    except Exception as err:
      if is_bookkeeping_error(err):
        return {"ok": False, "code": "BOOKKEEPING_ERROR", "error": err}
      return {"ok": False, "code": "INVOICE_PAID_BOOK_FAILED", "details": with_sale({"reason": str(err)})}

    # Fail closed: a real invoice must produce a payment voucher (a helper that returned None, e.g. a closed period).
    if not journal_entry_id:
      return {"ok": False, "code": "INVOICE_PAID_BOOK_FAILED", "details": with_sale({"reason": "no_journal_entry_created"})}

  # Written before the CAS update so the failure branches below can undo it together with the voucher.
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
        "source": payment_source,
        "externalRef": external_ref,
        "linkBasis": link_basis,
      },
    )
    if not recorded["ok"]:
      if journal_entry_id:
        await cancel_orphaned_payment_entry(
          session, company_id, user_id, journal_entry_id, "Automatiskt makulerad: betalningsraden kunde inte sparas efter bokförd betalning"
        )
      return {
        "ok": False,
        "code": "INVOICE_PAID_BOOK_FAILED",
        "details": with_sale({"reason": "payment_row_insert_failed", "error": recorded["error"]}),
      }
    payment_row_id = recorded["id"]

  # CAS guard: only update while the status is still payable. With the pro-rata rule on, a kontantmetoden entry is also
  # tied to the paid_amount it was computed from: when another payment moved it, two installments would overlap, or a whole
  # payment would book an installment's revenue and moms again. The band is the half öre the read-side checks allow.
  cas_paid = ""
  cas_params: dict[str, Any] = {}
  if is_real_invoice and use_cash_entry and pro_rata_enabled:
    planned_from = round_ore(prior_paid)
    cas_paid = (
      " AND COALESCE(paid_amount, 0) > :above AND COALESCE(paid_amount, 0) < :below"
      if planned_from == 0
      else " AND paid_amount > :above AND paid_amount < :below"
    )
    cas_params = {"above": planned_from - ORE_TOLERANCE, "below": planned_from + ORE_TOLERANCE}
  set_paid_at = ", paid_at = CAST(CAST(:paid_at AS text) AS timestamptz)" if paid_at else ""
  updated = None
  update_error: SQLAlchemyError | None = None
  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text(f"""
            UPDATE invoices SET status = :status, paid_amount = :paid, remaining_amount = :remaining{set_paid_at}
             WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status::text = ANY(:statuses){cas_paid}
            RETURNING id
          """),
          {
            "status": new_status,
            "paid": new_paid_amount,
            "remaining": new_remaining,
            **({"paid_at": paid_at} if paid_at else {}),
            "id": str(invoice["id"]),
            "c": str(company_id),
            "statuses": list(MATCHABLE_INVOICE_STATUSES),
            **cas_params,
          },
        )
      ).first()
  except SQLAlchemyError as error:
    update_error = error

  if updated is None:
    # The voucher already posted but the invoice row did not flip (a failed update, or a concurrent settle): cancel the
    # orphan so the GL does not diverge. Voucher first, then the row: a row the collections provider collected may only be
    # removed once its voucher is cancelled (block_delete_collected_payment).
    if journal_entry_id:
      await cancel_orphaned_payment_entry(
        session,
        company_id,
        user_id,
        journal_entry_id,
        "Automatiskt makulerad: fakturauppdatering misslyckades efter bokförd betalning"
        if update_error
        else "Automatiskt makulerad: dubblettbokning förhindrad av samtidighetsskydd",
      )
    await remove_invoice_payment_row(session, company_id, payment_row_id)
    return {"ok": False, "code": "UPDATE_FAILED", "error": update_error} if update_error else {"ok": False, "code": "INVOICE_PAID_RACE"}

  # Warned about a possible double payment and booked anyway: the books record it.
  if duplicate_guard_bypass and journal_entry_id:
    await record_invoice_duplicate_guard_bypass(
      session,
      company_id=company_id,
      invoice={
        "id": invoice["id"],
        "invoice_number": invoice.get("invoice_number"),
        "customer_name": customer_name,
        "currency": invoice.get("currency"),
        "total": invoice.get("total"),
        "total_sek": invoice.get("total_sek"),
        "exchange_rate": invoice.get("exchange_rate"),
      },
      payment_amount=payment_amount_in_invoice_currency,
      payment_date=payment_date,
      payment_account=None if custom_lines is not None else settlement_account_number,
      journal_entry_id=journal_entry_id,
      actor=duplicate_guard_bypass,
    )

  # Fully settled: retire every transaction's suggestion pointer at this invoice (no exceptTransactionId).
  if new_status == "paid":
    await clear_settled_invoice_suggestions(session, company_id, "invoice", str(invoice["id"]))

  await emit_invoice_paid_if_settled(
    session,
    {
      "newStatus": new_status,
      "invoice": {
        **invoice,
        **({"journal_entry_id": sale_journal_entry_id} if sale_journal_entry_id else {}),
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

  # A befarad kundförlust reserve the payment made unnecessary comes back in the same run (Dr 1519 / Cr 6352).
  await release_doubtful_reserve_after_change(session, company_id, user_id, {"invoiceId": invoice["id"], "entryDate": payment_date, "trigger": "payment"})

  return {
    "ok": True,
    "newStatus": new_status,
    "newPaidAmount": new_paid_amount,
    "newRemaining": new_remaining,
    "journalEntryId": journal_entry_id,
    "paidAt": paid_at,
    "saleJournalEntryId": sale_journal_entry_id,
    "warnings": sale_warnings,
  }


def _entry_id(entry: Any) -> str | None:
  if not entry:
    return None
  entry_id = entry.get("id") if isinstance(entry, Mapping) else getattr(entry, "id", None)
  return str(entry_id) if entry_id else None
