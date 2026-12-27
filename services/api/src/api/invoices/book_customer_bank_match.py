"""Book one bank receipt as the payment of one customer invoice (port of src/lib/invoices/book-customer-bank-match.ts,
invoicing.api.22; ported early by banking.delta.02 for the dashboard match route): the whole settlement behind every door
that matches them, as one function.

The order: every refusal first, on reads only (refuse_customer_bank_match, the duplicate guard, the payment plan, the
kontantmetoden and period gates, the verifikat's rows and their accounts, the sale's dry run), then the writes: the sale a
deferring company books first, the payment verifikat through the engine, the bank row claimed behind a compare-and-set, the
invoice behind a status compare-and-set, the invoice_payments row, then the retired suggestions, the invoice PDF and the
row's own underlag on the verifikat, the match log and the events.

A bank row that is already booked or ignored is refused, for every caller: matching such a row posted a second payment
verifikat, so one 1500 kr row moved 1930 by 3000 kr. The refusal names the verifikat and how the row opens again
(details.undo, BankRowUndo in api.transactions.is_booked).

A match that stops after the payment verifikat posted undoes its own writes and cancels the verifikat. Only the sale stays:
it is a correct booking of the sent invoice whatever happens to the match, so every later failure names it
(details.posted_ids, partialPostedIds).

A match nobody confirmed (args.unattended: an incoming payment that names its invoice by OCR) books the same way, with its
own match method and link basis in place of a person's, and one refusal more: a verifikat that would move a ruta of a
momsdeklaration already filed is left for a person (MATCH_INVOICE_UNATTENDED_FILED_VAT_PERIOD).
"""

import json
from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import account_validation
from api.bookkeeping import engine, invoice_entries, posting_port
from api.bookkeeping.booking_mode import cash_partial_block_reason
from api.bookkeeping.cancel_orphaned_entry import cancel_orphaned_payment_entry
from api.bookkeeping.invoice_business_events import InvoicePaymentLineFacts, InvoicePaymentPostingContext, invoice_payment_business_event
from api.bookkeeping.invoice_entries import bank_booking_context
from api.bookkeeping.invoice_lines import build_invoice_cash_lines, invoice_cash_bank_sek
from api.bookkeeping.invoice_payment_lines import build_invoice_match_clearing_lines, invoice_match_clearing_invoice_of, invoice_match_payment_description
from api.bookkeeping.ledger_carried_sek import carried_sek_of
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.link_stamp import link_basis_columns, link_basis_columns_for
from api.bookkeeping.rows import pg_error_message, pg_row
from api.bookkeeping.service import AccountsNotInChartError, is_bookkeeping_error
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.bookkeeping.unattended_ceiling import actor_unattended_ceiling, debit_total, unattended_ceiling_refusal
from api.common.error_messages import get_error_message
from api.common.js_json import js_number
from api.common.port_stub import PortStub
from api.companies.accounting_method import SettingsRead, check_accounting_method
from api.companies.entity_type import resolve_company_entity_type
from api.currency.currency_utils import is_kronor_currency
from api.events.bus import event_bus
from api.events.types import InvoiceMatchConfirmed, event
from api.invoices import sale_first
from api.invoices import service as invoices
from api.invoices.already_explained_guard import guard_duplicate_payment_voucher, record_duplicate_candidate_override
from api.invoices.apply_invoice_payment import db_number, paid_lines_ore_left
from api.invoices.customer_loss_doubtful import release_doubtful_reserve_after_change
from api.invoices.match_payment_plan import plan_transaction_invoice_match
from api.invoices.matchable_statuses import MATCHABLE_INVOICE_STATUSES
from api.money import round_ore, to_double
from api.transactions.inbox_underlag import propagate_underlag_for_booked_transaction
from api.transactions.invoice_document_refusal import invoice_document_refusal
from api.transactions.is_booked import bank_row_refusal_code, decide_bank_row_rebooking
from api.vat.voucher_filed_period_warning import filed_period_voucher_warning

type Refusal = dict[str, Any]
"""{ok: False, code, details?, error?, partialPostedIds?}, what session_failure_response answers."""


def _num(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def _refusal(code: str, details: Mapping[str, Any] | None = None, error: Any = None) -> Refusal:
  out: Refusal = {"ok": False, "code": code}
  if details is not None:
    out["details"] = dict(details)
  if error is not None:
    out["error"] = error
  return out


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.single()`: the row as PostgREST's JSON, or None on no row or any error."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().one_or_none()
  except DBAPIError:
    return None
  return pg_row(row) if row else None


async def _update(session: AsyncSession, sql: str, params: dict[str, Any]) -> tuple[int, DBAPIError | None]:
  """One Supabase update: how many rows it touched (the statement RETURNs them), and its error."""
  try:
    async with session.begin_nested():
      return len((await session.execute(text(sql), params)).all()), None
  except DBAPIError as err:
    return 0, err


def _row_refusal(transaction: Mapping[str, Any]) -> Refusal | None:
  """An expense row, or a row with an invoice, can be matched to no invoice."""
  if _num(transaction["amount"]) <= 0:
    return _refusal("MATCH_INVOICE_NOT_INCOME", {"amount": transaction["amount"]})
  if transaction.get("invoice_id"):
    return _refusal("MATCH_INVOICE_TX_ALREADY_LINKED", {"existingInvoiceId": transaction["invoice_id"]})
  return None


async def refuse_customer_bank_match(session: AsyncSession, company_id: Any, transaction: Mapping[str, Any], invoice: Mapping[str, Any]) -> Refusal | None:
  """refuseCustomerBankMatch: every refusal that reads only the bank row and the invoice, for the booking below and for the
  MCP stagings. The row must be an income row with no invoice, open by the gate every booking door shares; the invoice a
  faktura, with no credit note against it, open, and without a payment verifikat its status leaked past."""
  row = _row_refusal(transaction)
  if row:
    return row
  document = invoice_document_refusal(invoice)
  if document:
    return {"ok": False, **document}
  if invoice["status"] not in MATCHABLE_INVOICE_STATUSES:
    return _refusal("MATCH_INVOICE_NOT_OPEN", {"currentStatus": invoice["status"]})

  rebooking = await decide_bank_row_rebooking(session, company_id, transaction, replace=False)
  if rebooking["outcome"] == "refuse":
    return _refusal(
      bank_row_refusal_code(rebooking, "MATCH_INVOICE_TX_ALREADY_BOOKED"),
      {"journal_entry_id": rebooking["journalEntryId"], "voucher": rebooking["voucher"], "via": rebooking["via"], "undo": rebooking["undo"]},
    )

  # Hard-duplicate guard: the invoice reads 'sent' or 'overdue' but already has a payment voucher attached (a status leak):
  # booking again would double-credit 1510. Partially paid invoices pass: further payments are legitimate.
  if invoice["status"] in ("sent", "overdue"):
    existing = await _one(
      session,
      "SELECT journal_entry_id FROM invoice_payments WHERE company_id = :c AND invoice_id = CAST(:i AS uuid) AND journal_entry_id IS NOT NULL LIMIT 1",
      {"c": company_id, "i": str(invoice["id"])},
    )
    if existing:
      return _refusal("MATCH_INVOICE_ALREADY_HAS_PAYMENT_VOUCHER", {"existing_journal_entry_id": existing["journal_entry_id"]})
  return None


async def _settings_read(session: AsyncSession, company_id: Any) -> SettingsRead:
  try:
    async with session.begin_nested():
      row = (
        (await session.execute(text("SELECT accounting_method, entity_type FROM company_settings WHERE company_id = :c"), {"c": company_id}))
        .mappings()
        .one_or_none()
      )
  except DBAPIError as err:
    return SettingsRead(data=None, error=err)
  return SettingsRead(data=row)


_INVOICE = """
  SELECT i.*, (SELECT to_jsonb(cu) FROM customers cu WHERE cu.id = i.customer_id) AS customer,
         COALESCE((SELECT json_agg(to_jsonb(ii) ORDER BY ii.sort_order, ii.created_at, ii.id) FROM invoice_items ii WHERE ii.invoice_id = i.id),
                  '[]'::json) AS items,
         COALESCE((SELECT json_agg(json_build_object('id', cn.id, 'status', cn.status, 'creation_complete', cn.creation_complete))
                   FROM invoices cn WHERE cn.credited_invoice_id = i.id), '[]'::json) AS credit_notes
  FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = :c
"""


async def book_customer_bank_match(ctx: Any, args: Mapping[str, Any]) -> dict[str, Any]:
  """bookCustomerBankMatch. `ctx` is an OperationContext {session, company_id, user_id, log}; `args` {transactionId,
  invoiceId, customLines? (user-edited rows, which must balance), manualExchangeRate? (off the bank statement),
  overpaymentAccount? and overpaymentAmount? (where a SEK excess of a krona or more goes, and the excess the caller was
  shown: booked exactly or MATCH_OVERPAYMENT_CHANGED, crm#1045), feeAccount? and feeAmount? (the mirror for a payment
  provider's fee, crm#1364), force? and expectedJournalEntryId? (override MATCH_INVOICE_POSSIBLE_DUPLICATE, bound to the
  candidate the caller saw), overrideVia (which door honoured it), unattended? {match: {method, confidence, newState?},
  linkBasis: {basis, evidence?}}}.

  {ok: True, journalEntryId, invoiceStatus, paidAt, paidAmount, remainingAmount, category (the row's own: a match never
  guesses one), saleJournalEntryId, saleWarnings, overpayment, fee} or a Refusal."""
  session: AsyncSession = ctx.session
  company_id, user_id, log = ctx.company_id, ctx.user_id, ctx.log
  transaction_id, invoice_id = str(args["transactionId"]), str(args["invoiceId"])
  custom_lines = args.get("customLines")
  unattended = args.get("unattended")

  transaction = await _one(session, "SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction_id, "c": company_id})
  if transaction is None:
    return _refusal("TX_CATEGORIZE_TX_NOT_FOUND")
  row = _row_refusal(transaction)
  if row:
    return row
  invoice = await _one(session, _INVOICE, {"id": invoice_id, "c": company_id})
  if invoice is None:
    return _refusal("MATCH_INVOICE_NOT_FOUND")

  refused = await refuse_customer_bank_match(session, company_id, transaction, invoice)
  if refused:
    return refused

  # Soft-duplicate guard: a manual verifikation that already books this receipt would be booked a second time. force is
  # bound to the candidate the caller saw: re-detected here. A failed detection continues without force and refuses with it.
  duplicate = await guard_duplicate_payment_voucher(
    session,
    company_id,
    transaction,
    {"force": args.get("force") is True, "expected_journal_entry_id": args.get("expectedJournalEntryId")},
    {"onDetectError": lambda err: log.warning("customer bank match: duplicate detection failed", error=repr(err))},
  )
  if duplicate["status"] == "blocked":
    return _refusal("MATCH_INVOICE_POSSIBLE_DUPLICATE", {"candidate": duplicate["candidate"]})
  if duplicate["status"] == "mismatch":
    return _refusal(
      "MATCH_INVOICE_FORCE_CANDIDATE_MISMATCH",
      {"expected_journal_entry_id": duplicate["expected_journal_entry_id"], "detected_journal_entry_id": duplicate["detected_journal_entry_id"]},
    )

  # FX resolution, overshoot guard and paid/remaining math: one plan with the stagings and the preview's steps, so a dialog
  # never shows a booking this refuses.
  match_plan = await plan_transaction_invoice_match(
    session,
    transaction,
    invoice,
    {"overpaymentAccount": args.get("overpaymentAccount"), "feeAccount": args.get("feeAccount"), "manualExchangeRate": args.get("manualExchangeRate")},
  )
  if not match_plan["ok"]:
    if match_plan["code"] == "MATCH_INVOICE_TX_FX_RATE_MISSING":
      return _refusal(match_plan["code"], {"transaction_currency": transaction["currency"], "transaction_date": transaction["date"]})
    if match_plan["code"] == "MATCH_INVOICE_FX_RATE_UNAVAILABLE":
      return _refusal(
        match_plan["code"],
        {"transaction_currency": transaction["currency"], "invoice_currency": invoice["currency"], "payment_date": transaction["date"]},
      )
    return _refusal(match_plan["code"], {"currency": match_plan["currency"], **match_plan["details"]})
  # The caller was shown one excess and one fee: book those or nothing. A payment applied to the invoice since would
  # otherwise book another amount than the one confirmed.
  overpayment, fee = match_plan["overpayment"], match_plan["fee"]
  shown_excess = round_ore(_num(args.get("overpaymentAmount")))
  current_excess = overpayment["amount"] if overpayment else round_ore(0)
  if shown_excess != current_excess:
    return _refusal("MATCH_OVERPAYMENT_CHANGED", {"shown_excess": shown_excess, "current_excess": current_excess})
  shown_fee = round_ore(_num(args.get("feeAmount")))
  current_fee = fee["amount"] if fee else round_ore(0)
  if shown_fee != current_fee:
    return _refusal("MATCH_PAYMENT_FEE_CHANGED", {"shown_fee": shown_fee, "current_fee": current_fee})
  fx = match_plan["fx"]
  overpayment_account = overpayment["account"] if overpayment else None
  fee_account = fee["account"] if fee else None
  plan = match_plan["plan"]
  new_paid_amount, new_remaining, is_fully_paid, new_status = plan["newPaidAmount"], plan["newRemaining"], plan["isFullyPaid"], plan["newStatus"]
  paid_at = invoices.paid_at_from_date(transaction["date"]) if is_fully_paid else None

  # Fail closed (accounted#58): planned as faktureringsmetoden, a kontantmetod invoice that was never booked would only
  # clear 1510.
  settings = await _settings_read(session, company_id)
  method = check_accounting_method(settings)
  if not method.ok:
    log.error("customer bank match refused: accounting method unavailable", error=repr(method.error))
    return _refusal(str(method.code), method.details)
  accounting_method = method.accounting_method
  entity_type = await resolve_company_entity_type(session, company_id, settings.data["entity_type"] if settings.data else None)

  # The cash account THIS transaction belongs to, never a hardcoded 1930 (BFL 5 kap 1-2 §).
  payment_account = await resolve_settlement_account(session, company_id, transaction["cash_account_id"], log)

  # The verifikat's shape follows the INVOICE's booking state, not the company's current setting: an invoice booked at send
  # must clear 1510. Only an invoice with no verifikat on a kontantmetod company recognises revenue and VAT at payment.
  invoice_already_booked = bool(invoice.get("journal_entry_id"))
  use_cash_entry = not invoice_already_booked and accounting_method == "cash" and is_fully_paid

  # The cash entry books the FULL total and never touches 1510, so a partial payment or a part-paid completion of a
  # never-booked invoice has no shape here.
  cash_block = cash_partial_block_reason(
    invoice_already_booked=invoice_already_booked,
    accounting_method=accounting_method,
    prior_paid_amount=invoice.get("paid_amount"),
    pays_remaining_in_full=is_fully_paid,
  )
  if cash_block:
    return _refusal(
      "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED", {"reason": cash_block, "payment_amount": match_plan["paidAmount"], "invoice_total": invoice["total"]}
    )

  if custom_lines:
    balance = line_balance(custom_lines)
    if not balance.balanced:
      return _refusal("INVOICE_PAID_LINES_UNBALANCED", {"totalDebit": balance.total_debit, "totalCredit": balance.total_credit})

  # One open period for every booking shape: the cash builder alone returns None for a closed one.
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, transaction["date"])
  if not fiscal_period_id:
    return _refusal("INVOICE_PAID_NO_FISCAL_PERIOD", {"payment_date": transaction["date"]})

  # What stands after a failure: the sale once booked, and a payment verifikat that could not be cancelled. A partial
  # commit, never a clean refusal.
  posted_ids: dict[str, str] = {}

  def with_posted(failure: Refusal) -> Refusal:
    if not posted_ids:
      return failure
    return {
      **failure,
      "details": {**(failure.get("details") or {}), **posted_ids, "posted_ids": dict(posted_ids)},
      "partialPostedIds": dict(posted_ids),
    }

  async def cancel_payment_entry(payment_entry_id: str, explanation: str) -> None:
    if not await cancel_orphaned_payment_entry(session, company_id, user_id, payment_entry_id, explanation):
      posted_ids["payment_journal_entry_id"] = payment_entry_id

  def booking_failure(err: BaseException) -> Refusal:
    if isinstance(err, AccountsNotInChartError):
      return with_posted(_refusal(err.code, {"account_numbers": err.accountNumbers}, err))
    # A foreign invoice with no booking rate is a missing input, retryable once the rate is on file; typed bookkeeping
    # errors (period locked, above an API key's ceiling) keep their registered envelope the same way.
    code = getattr(err, "code", None)
    if code in ("MATCH_INVOICE_BOOKING_RATE_MISSING", "INVOICE_FX_RATE_MISSING") or is_bookkeeping_error(err):
      return with_posted(_refusal(code if isinstance(code, str) else "INVOICE_PAID_BOOK_FAILED", error=err))
    log.error("customer bank match: the payment verifikat failed", error=repr(err), postedIds=dict(posted_ids))
    return with_posted(_refusal("INVOICE_PAID_BOOK_FAILED", {"reason": get_error_message(err, context="invoice")}))

  # Faktureringsmetoden with defer_invoice_booking: an invoice sent without its verifikat gets its sale booked first, and the
  # payment then clears the 1510 it debits. The plan is that step's dry run and the payment date's lock, so a refusal comes
  # before anything is written. Edited rows that book the revenue themselves carry the sale already.
  sale_ctx = sale_first.SaleFirstContext(session, company_id, user_id, log)
  sale_plan: sale_first.SaleFirstPlan | sale_first.SaleFirstRefusal = sale_first.SALE_FIRST_NOT_REQUIRED
  if not custom_lines or sale_first.clears_receivable(custom_lines):
    sale_plan = await sale_first.plan_sale_before_settlement(sale_ctx, invoice, settlement_date=transaction["date"])
  if isinstance(sale_plan, sale_first.SaleFirstRefusal):
    return _refusal(sale_plan.code, sale_plan.details, sale_plan.error)

  # The rows, built up front so the builders' own refusals and the chart check come before anything is written: the same
  # builders the booking uses and the preview shows.
  customer = invoice.get("customer")
  customer_name = customer.get("name") if isinstance(customer, dict) else None
  cash_options = {"deferDeductionShare": accounting_method == "cash", "feeAccount": fee_account}
  try:
    # Edited rows that settle the invoice in full clear what 1510 carries for it when its verifikat booked the
    # öresavrundning: the plan above reads the bank row only. Kronor on both sides only: a foreign bank row's gap is a
    # kursdifferens, not öresavrundning.
    checks_edited_rows = bool(custom_lines) and is_fully_paid and not fx["required"] and is_kronor_currency(invoice["currency"])
    carried_sek: Any = None
    if not use_cash_entry and (not custom_lines or checks_edited_rows):
      carried_sek = sale_plan.receivable_sek if sale_plan.required else await carried_sek_of(session, company_id, "customer", invoice)
    if custom_lines and checks_edited_rows:
      ore_left = paid_lines_ore_left(invoice, custom_lines, invoice["currency"], carried_sek)
      if ore_left:
        return _refusal("INVOICE_PAID_ORE_LEFT", ore_left)
    if custom_lines:
      payment_lines = custom_lines
    elif use_cash_entry:
      payment_lines = build_invoice_cash_lines(
        invoice, entity_type, customer_name, payment_account, invoice_cash_bank_sek(transaction), overpayment_account, cash_options
      )["lines"]
    else:
      # Cross-currency: the converted invoice-currency amount, so 1510 is credited proportionally and the FX difference is
      # posted.
      payment_lines = build_invoice_match_clearing_lines(
        transaction,
        invoice_match_clearing_invoice_of(invoice, carried_sek),
        fx["paidInInvoiceCurrency"] if fx["required"] else None,
        payment_account,
        overpayment_account,
        fee_account,
      )["lines"]
  except PortStub:
    raise
  except Exception as err:
    return booking_failure(err)

  unresolvable = await account_validation.find_unresolvable_accounts(session, company_id, [line["account_number"] for line in payment_lines])
  if unresolvable:
    return _refusal("ACCOUNTS_NOT_IN_CHART", error=AccountsNotInChartError(unresolvable))

  # An API key's unattended ceiling, on the payment verifikat, before the sale posts anything: the engine refuses it at
  # commit too, but by then the sale would stand without the payment.
  if actor_unattended_ceiling() is not None:
    over_ceiling = unattended_ceiling_refusal(debit_total(payment_lines))
    if over_ceiling:
      return _refusal(over_ceiling.code, error=over_ceiling)

  # A match nobody confirmed never changes a filed momsdeklaration: under kontantmetoden the payment books the moms, and a
  # sale booked first books it on the invoice date. A check that cannot be made refuses too.
  if unattended:
    postings = [{"entry_date": transaction["date"], "lines": payment_lines}]
    if sale_plan.required:
      postings.append({"entry_date": sale_plan.entry["entry_date"], "lines": sale_plan.entry["lines"]})
    for posting in postings:
      try:
        filed = await filed_period_voucher_warning(session, company_id, posting, "bank_row")
      except PortStub:
        raise
      except Exception as err:
        log.warning("customer bank match: filed VAT period check failed; left for a person", error=repr(err))
        return _refusal("MATCH_INVOICE_UNATTENDED_FILED_VAT_PERIOD", {"entry_date": posting["entry_date"], "check_failed": True})
      if filed:
        return _refusal("MATCH_INVOICE_UNATTENDED_FILED_VAT_PERIOD", {"entry_date": posting["entry_date"], **filed["details"]})

  # From here on the match writes. The sale first: a correct booking of the sent invoice whatever happens to the match.
  sale = await sale_first.book_sale_before_settlement(sale_ctx, sale_plan)
  if isinstance(sale, sale_first.SaleFirstRefusal):
    return _refusal(sale.code, sale.details, sale.error)
  if sale.booked_here and sale.journal_entry_id:
    posted_ids["sale_journal_entry_id"] = sale.journal_entry_id

  # Why the bank line, the verifikat and the payment row are linked: the caller named this bank line for this invoice, or
  # the rule that matched it unattended.
  link_basis = unattended["linkBasis"] if unattended else {"basis": "user_confirmed"}

  def posting() -> InvoicePaymentPostingContext:
    """The posting port: what the door saw, read only while POSTING_EVENTS is on."""
    return {
      "link_basis": link_basis_columns_for(link_basis),
      "settled_amount": round_ore(to_double(new_paid_amount) - _num(invoice["paid_amount"])),
    }

  try:
    if use_cash_entry and not custom_lines:
      journal_entry = await invoice_entries.create_invoice_cash_entry(
        session,
        company_id,
        user_id,
        invoice,
        transaction["date"],
        entity_type,
        customer_name,
        payment_account,
        transaction,
        overpayment_account,
        posting,
        cash_options,
      )
    else:
      # Edited rows keep their routing's source_type so the payment sync (which keys off invoice_paid /
      # invoice_cash_payment) keeps working.
      entry_input = {
        "fiscal_period_id": fiscal_period_id,
        "entry_date": transaction["date"],
        "description": invoice_match_payment_description(invoice),
        "source_type": "invoice_cash_payment" if custom_lines and use_cash_entry else "invoice_paid",
        "source_id": invoice["id"],
        "bank_booking_context": [bank_booking_context(transaction, payment_account)],
        "lines": payment_lines,
      }
      facts = InvoicePaymentLineFacts(payment_account=None if custom_lines else payment_account, generated=not custom_lines, bank_line=True)
      journal_entry = await posting_port.post_journal_entry(
        session,
        company_id,
        user_id,
        event=lambda: invoice_payment_business_event(invoice, entry_input, facts, posting()),
        input_=entry_input,
      )
  except PortStub:
    raise
  except Exception as err:
    return booking_failure(err)
  # Fail closed: the invoice is never marked paid without its verifikat.
  if not journal_entry or not journal_entry.get("id"):
    return with_posted(_refusal("INVOICE_PAID_BOOK_FAILED", {"reason": "no_journal_entry_created"}))
  payment_entry_id = str(journal_entry["id"])

  # Claim the bank row right after its payment verifikat posts, as a compare-and-set on what the gate read: a concurrent
  # booking or match of the row makes this a no-op, and the verifikat just posted is cancelled instead of standing next to
  # the other booking. The pointer the gate let through is null, or a verifikat no longer posted. The category stays the
  # row's own, and a stale link's method must not survive the new pointer.
  link_columns = link_basis_columns_for(link_basis)
  claimed, claim_error = await _update(
    session,
    """
      UPDATE transactions SET invoice_id = CAST(:inv AS uuid), potential_invoice_id = NULL, journal_entry_id = CAST(:je AS uuid), is_business = true,
             reconciliation_method = NULL, link_basis = :basis, link_evidence = CAST(:evidence AS jsonb)
      WHERE id = CAST(:id AS uuid) AND company_id = :c AND invoice_id IS NULL AND journal_entry_id IS NOT DISTINCT FROM CAST(:prior AS uuid)
      RETURNING id
    """,
    {
      "inv": invoice_id,
      "je": payment_entry_id,
      "basis": link_columns["link_basis"],
      "evidence": _jsonb(link_columns["link_evidence"]),
      "id": transaction_id,
      "c": company_id,
      "prior": transaction["journal_entry_id"],
    },
  )
  if claim_error is not None or claimed == 0:
    await cancel_payment_entry(payment_entry_id, "Automatiskt makulerad: dubblettbokning förhindrad av samtidighetsskydd")
    if claim_error is not None:
      log.error("failed to link transaction to invoice", error=pg_error_message(claim_error))
      return with_posted(_refusal("MATCH_INVOICE_LINK_TX_FAILED"))
    return with_posted(_refusal("MATCH_INVOICE_TX_ALREADY_BOOKED", {"journal_entry_id": None, "voucher": None, "via": "concurrent", "undo": None}))

  async def unwind(explanation: str, *, undo_invoice: bool) -> None:
    """Undo what this call wrote after the payment verifikat, newest first, and cancel the verifikat: a match that stops here
    must leave neither a payment verifikat with no payment nor an invoice settled by a cancelled one. Each write is a
    compare-and-set on this call's own state, so nothing a concurrent request wrote is touched."""
    if undo_invoice:
      _, error = await _update(
        session,
        """
          UPDATE invoices SET status = :status, paid_at = CAST(CAST(:paid_at AS text) AS timestamptz), paid_amount = :paid, remaining_amount = :remaining
          WHERE id = CAST(:id AS uuid) AND company_id = :c AND status = :new_status AND paid_amount = :new_paid RETURNING id
        """,
        {
          "status": invoice["status"],
          "paid_at": invoice.get("paid_at"),
          "paid": db_number(invoice["paid_amount"]),
          "remaining": db_number(invoice["remaining_amount"]),
          "id": invoice_id,
          "c": company_id,
          "new_status": new_status,
          "new_paid": new_paid_amount,
        },
      )
      if error is not None:
        log.error("customer bank match: invoice update not undone", error=pg_error_message(error), journalEntryId=payment_entry_id)
    _, release_error = await _update(
      session,
      """
        UPDATE transactions SET invoice_id = NULL, potential_invoice_id = CAST(:potential AS uuid), journal_entry_id = CAST(:prior AS uuid),
               is_business = :is_business, reconciliation_method = :method
        WHERE id = CAST(:id AS uuid) AND company_id = :c AND journal_entry_id = CAST(:je AS uuid) RETURNING id
      """,
      {
        "potential": transaction.get("potential_invoice_id"),
        "prior": transaction["journal_entry_id"],
        "is_business": transaction.get("is_business"),
        "method": transaction.get("reconciliation_method"),
        "id": transaction_id,
        "c": company_id,
        "je": payment_entry_id,
      },
    )
    if release_error is not None:
      log.error("customer bank match: bank row not released", error=pg_error_message(release_error), journalEntryId=payment_entry_id)
    await cancel_payment_entry(payment_entry_id, explanation)

  # Optimistic lock: the invoice must still be in a matchable state.
  updated, update_error = await _update(
    session,
    """
      UPDATE invoices SET status = :status, paid_at = CAST(CAST(:paid_at AS text) AS timestamptz), paid_amount = :paid, remaining_amount = :remaining
      WHERE id = CAST(:id AS uuid) AND company_id = :c AND status = ANY(CAST(:statuses AS text[])) RETURNING id
    """,
    {
      "status": new_status,
      "paid_at": paid_at,
      "paid": new_paid_amount,
      "remaining": new_remaining,
      "id": invoice_id,
      "c": company_id,
      "statuses": list(MATCHABLE_INVOICE_STATUSES),
    },
  )
  if update_error is not None:
    log.error("failed to update invoice status", error=pg_error_message(update_error))
    await unwind("Automatiskt makulerad: matchningen kunde inte sparas", undo_invoice=False)
    return with_posted(_refusal("INVOICE_PAID_BOOK_FAILED", error=update_error))
  if updated == 0:
    # Settled by a concurrent request: the verifikat belongs to no payment.
    await unwind("Automatiskt makulerad: dubblettbokning förhindrad av samtidighetsskydd", undo_invoice=False)
    return with_posted(_refusal("MATCH_INVOICE_ALREADY_PAID"))

  # Provenance for a manually supplied rate: one typed off a bank statement overrides ML 8 kap 21-23 § and must leave a trail
  # on the payment row (BFL 5 kap 6-7 §).
  manual_rate_note = (
    f"Manuell valutakurs {js_number(to_double(fx['rate']))} {invoice['currency']}/SEK (betalningsdatum {transaction['date']})"
    if fx["required"] and fx["source"] == "manual"
    else None
  )

  # The AR sub-ledger row, through the single writer: the amount APPLIED to the invoice, never the cash received, so a
  # whole-krona overshoot absorbed on 3740 stays out of the receivable (#2250). The rate is the one actually used.
  recorded = await invoices.record_invoice_payment_row(
    session,
    {
      "userId": str(user_id),
      "companyId": str(company_id),
      "invoice": invoice,
      "paymentDate": transaction["date"],
      "newPaidAmount": new_paid_amount,
      "journalEntryId": payment_entry_id,
      "transactionId": transaction_id,
      "exchangeRate": fx["rate"] if fx["required"] else invoice["exchange_rate"],
      "notes": manual_rate_note,
      "source": "bank",
      "linkBasis": link_basis,
    },
  )
  if not recorded["ok"]:
    await unwind("Automatiskt makulerad: betalningen kunde inte registreras på fakturan", undo_invoice=True)
    if recorded.get("code") == "23505":
      return with_posted(_refusal("MATCH_INVOICE_DUPLICATE_PAYMENT"))
    log.error("failed to record invoice payment", error=recorded.get("error"))
    return with_posted(_refusal("MATCH_INVOICE_RECORD_PAYMENT_FAILED"))

  # The invoice is settled, so every OTHER row still suggesting it is dead (issue #1259). This row's own suggestion went
  # with the claim.
  if is_fully_paid:
    await invoices.clear_settled_invoice_suggestions(session, str(company_id), "invoice", invoice_id, {"exceptTransactionId": transaction_id})

  await _attach_invoice_pdf(session, company_id, user_id, log, invoice.get("journal_entry_id") or sale.journal_entry_id, payment_entry_id)

  # The bank row's own underlag, as on every booking of a row (BFL 5 kap 6-7 §). After the last step that can unwind:
  # anchoring cannot be undone, so a verifikat this match cancels must never get it.
  await propagate_underlag_for_booked_transaction(session, company_id, transaction_id, payment_entry_id)

  # The override was acted on: a durable behandlingshistorik record (BFNAR 2013:2 p. 9.16).
  if duplicate["status"] == "overridden":
    await record_duplicate_candidate_override(
      session,
      company_id,
      transaction_id,
      duplicate["candidate"],
      {"actor": {"type": "user", "id": str(user_id)}, "via": args["overrideVia"]},
      lambda err: log.warning("customer bank match: failed to record override behandlingshistorik", error=repr(err)),
    )

  matched = unattended["match"] if unattended else {"method": "manual_confirm", "confidence": 1.0}
  await invoices.log_match_event(
    session,
    user_id,
    transaction_id,
    "auto_matched" if unattended else "matched",
    {
      "invoiceId": invoice_id,
      "matchConfidence": matched["confidence"],
      "matchMethod": matched["method"],
      # rate_source and exchange_rate keep a user-supplied rate on a money path distinguishable from a Riksbanken lookup.
      "newState": {
        "status": new_status,
        "paid_amount": new_paid_amount,
        "remaining_amount": new_remaining,
        "rate_source": fx["source"] if fx["required"] else None,
        "exchange_rate": to_double(fx["rate"]) if fx["required"] else None,
        **(matched.get("newState") or {}),
      },
    },
  )

  settled_invoice = {**invoice, "status": new_status, "paid_at": paid_at, "paid_amount": new_paid_amount, "remaining_amount": new_remaining}
  try:
    await event_bus.emit(
      event(
        InvoiceMatchConfirmed(
          invoice=settled_invoice,
          transaction={
            **transaction,
            "invoice_id": invoice_id,
            "potential_invoice_id": None,
            "journal_entry_id": payment_entry_id,
            "is_business": True,
          },
          user_id=str(user_id),
          company_id=str(company_id),
        )
      ),
      session=session,
    )
  except Exception as err:
    log.warning("invoice.match_confirmed event emission failed", error=str(err))
  # A match that settles the invoice in full is its invoice.paid transition; a partial match is not. The status
  # compare-and-set admits one winner, so this fires once.
  await invoices.emit_invoice_paid_if_settled(
    session,
    {
      "newStatus": new_status,
      "invoice": settled_invoice,
      "paymentAmount": round_ore(to_double(new_paid_amount) - _num(invoice["paid_amount"])),
      "paymentDate": transaction["date"],
      "userId": str(user_id),
      "companyId": str(company_id),
    },
  )
  # A befarad kundförlust reserve the payment made unnecessary comes back (Dr 1519 / Cr 6352), as on every payment path.
  await release_doubtful_reserve_after_change(
    session, company_id, user_id, {"invoiceId": invoice["id"], "entryDate": transaction["date"], "trigger": "payment"}
  )

  return {
    "ok": True,
    "journalEntryId": payment_entry_id,
    "invoiceStatus": new_status,
    "paidAt": paid_at,
    "paidAmount": new_paid_amount,
    "remainingAmount": new_remaining,
    "category": transaction.get("category"),
    "saleJournalEntryId": sale.journal_entry_id if sale.booked_here else None,
    "saleWarnings": sale.warnings,
    "overpayment": overpayment,
    "fee": fee,
  }


def _jsonb(value: Any) -> str | None:
  return None if value is None else json.dumps(value)


async def _attach_invoice_pdf(
  session: AsyncSession, company_id: Any, user_id: Any, log: Any, invoice_journal_entry_id: str | None, payment_entry_id: str
) -> None:
  """Underlag for the payment verifikat: the invoice's own PDF, linked at issue or booked first above.
  document_attachments.journal_entry_id is one-to-one, so a parallel row points at the same storage path: the same WORM file,
  a second verifikat. Non-blocking: the match stands."""
  if not invoice_journal_entry_id:
    return
  ids = {"paymentJournalEntryId": payment_entry_id, "invoiceJournalEntryId": invoice_journal_entry_id}
  invoice_doc = await _one(
    session,
    """
      SELECT storage_path, file_name, file_size_bytes, mime_type, sha256_hash FROM document_attachments
      WHERE journal_entry_id = CAST(:je AS uuid) AND company_id = :c AND is_current_version = true LIMIT 1
    """,
    {"je": invoice_journal_entry_id, "c": company_id},
  )
  if invoice_doc is None:
    return
  link = link_basis_columns("system_derived", {"rule_id": "invoice_document_on_payment"})
  _, attach_error = await _update(
    session,
    """
      INSERT INTO document_attachments (user_id, company_id, uploaded_by, upload_source, storage_path, file_name, file_size_bytes, mime_type,
                                        sha256_hash, journal_entry_id, link_basis, link_evidence)
      VALUES (:u, :c, :u, 'system', :storage_path, :file_name, :file_size_bytes, :mime_type, :sha256_hash, CAST(:je AS uuid), :basis,
              CAST(:evidence AS jsonb))
      RETURNING id
    """,
    {"u": user_id, "c": company_id, "je": payment_entry_id, "basis": link["link_basis"], "evidence": _jsonb(link["link_evidence"]), **invoice_doc},
  )
  if attach_error is not None:
    log.warning("failed to attach invoice PDF to payment journal entry", attachError=pg_error_message(attach_error), **ids)
