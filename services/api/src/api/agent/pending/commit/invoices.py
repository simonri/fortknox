"""The approvals of customer and supplier invoices, except sending (from src/lib/pending-operations/commit.ts)."""

from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy.exc import DBAPIError

from api.accounts.ops import db_message, sqlstate
from api.agent.pending.build_staged_invoice import build_staged_invoice
from api.agent.pending.commit.registers import emit_invoice_created, sales_order_failure
from api.agent.pending.commit.results import (
  Approval,
  BookingContext,
  ExecutorResult,
  accounting_method_refusal,
  exchange_rate_retry_later,
  first_issue_refusal,
  load_booking_context,
  log,
  message_sv,
  parse_staged,
  read_row,
  registry_refusal,
  sale_first_refusal_result,
  string_list,
  thrown_message,
)
from api.agent.pending.errors import PartialCommitError
from api.agent.pending.schemas.update_invoice import UpdateInvoiceParamsSchema
from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.service import AccountsNotInChartError, is_bookkeeping_error
from api.common.api_schemas.invoices import ConvertQuotePartSchema
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.js_error import is_number
from api.common.match_si_tx_already_booked import bank_row_already_booked_messages
from api.common.structured_errors import get_error_entry, si_create_invalid_input_messages
from api.common.zod import safe_parse, zod_output
from api.companies.accounting_method import ACCOUNTING_METHOD_MISSING, ACCOUNTING_METHOD_UNREADABLE
from api.currency.riksbanken import is_exchange_rate_temporarily_unavailable
from api.invoices import build_invoice_write
from api.invoices.book_customer_bank_match import book_customer_bank_match
from api.invoices.collections_batch_commit import commit_collections_daily_batch
from api.invoices.convert_to_invoice import convert_to_invoice
from api.invoices.credit_invoice import CREDIT_NOTE_NOT_DELIVERED, credit_invoice
from api.invoices.credit_note_refund_plan import RefundRefusal
from api.invoices.customer_loss_doubtful import release_doubtful_reserve_after_change
from api.invoices.drafts import delete_draft_invoice, insert_invoice_items, is_editable_invoice_draft, replace_invoice_items
from api.invoices.duplicate_payment_candidates import find_duplicate_payment_candidates_for_invoice
from api.invoices.insert_row import insert_returning, update_returning
from api.invoices.invoice_payable import invoice_payable_refusal
from api.invoices.numbering import generate_quote_number
from api.invoices.payee import PaymentAccountResult, resolve_invoice_payee_choice, resolve_invoice_payment_account
from api.invoices.quote_partial_invoice import QuoteInvoicePart
from api.invoices.refund_credit_note import describe_refund_failure, refund_credit_note
from api.invoices.register_booked_invoice import BookedInvoiceRefusal, RegisterBookedInvoiceParamsSchema, register_booked_invoice
from api.invoices.register_booked_invoice_mode import is_register_booked_invoice_params
from api.invoices.reminders_batch_commit import commit_reminder_daily_batch
from api.invoices.rot_rut_link_voucher import link_rot_rut_payout_voucher
from api.invoices.rot_rut_match_transaction import match_transaction_to_rot_rut_payout
from api.invoices.rows import select_invoice_with_customer_and_items
from api.invoices.settle_invoice_payment import settle_invoice_payment
from api.invoices.supplier_voucher_matching import link_supplier_invoice_to_voucher
from api.invoices.voucher_matching import LinkOutcome, link_invoice_to_voucher
from api.operations.inbox_convert import convert_inbox_item_to_supplier_invoice, staged_conversion
from api.operations.types import OperationContext
from api.reconciliation import db
from api.sales_orders.convert import convert_to_sales_order
from api.supplier_invoices.attest_service import approve_supplier_invoice
from api.supplier_invoices.credit import CreditSupplierInvoiceInputSchema, credit_supplier_invoice
from api.supplier_invoices.register_booked import BookedSupplierInvoiceRefusal, RegisterBookedSupplierInvoiceParamsSchema, register_booked_supplier_invoice

_BY_ID: Final = "id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"


def operation_context(approval: Approval, operation: str) -> OperationContext:
  return OperationContext(session=approval.session, company_id=approval.company_id, user_id=approval.user_id, log=log.bind(operation=operation))


async def load_invoice(approval: Approval, invoice_id: Any) -> dict[str, Any] | None:
  """`select('*, customer:customers(*), items:invoice_items(*)')` of the company's invoice; None when it cannot be read."""
  if not invoice_id:
    return None
  return await db.guarded(approval.session, lambda: select_invoice_with_customer_and_items(approval.session, str(invoice_id), approval.company_id), None)


# ── ROT/RUT payouts ──────────────────────────────────────────────────────────────────────────────────────────


def _en_refusal(code: str, details: Any) -> ExecutorResult:
  """A refusal whose message is the registry's English text, as these executors answer it."""
  entry = get_error_entry(code)
  refusal: ExecutorResult = {"error": entry.message_en if entry else code, "errorCode": code, "status": entry.http_status if entry else 500}
  if details:
    refusal["data"] = details
  return refusal


async def commit_settle_rot_rut_payout(approval: Approval) -> ExecutorResult:
  """Book Skatteverkets ROT/RUT-utbetalning from the bank row against its begäran (one or several, #2239), through the writer of the dashboard's
  match route, which re-checks everything."""
  transaction_id, request_ids = approval.params.get("transaction_id"), string_list(approval.params.get("request_ids"))
  if not transaction_id or not request_ids:
    return {"error": "transaction_id and request_ids are required", "status": 400}
  outcome = await match_transaction_to_rot_rut_payout(
    approval.session, approval.user_id, approval.company_id, {"transactionId": transaction_id, "requestIds": request_ids}, log
  )
  if not outcome["ok"]:
    # A race or a failed row link comes AFTER the voucher posted: failed_partial with its id, so nobody books it twice.
    if outcome["kind"] == "code":
      details = outcome.get("details")
      refusal = _en_refusal(outcome["code"], details)
      posted = (details or {}).get("journal_entry_id")
      if isinstance(posted, str):
        refusal["partialPostedIds"] = {"journal_entry_id": posted}
      return refusal
    error = outcome.get("error")
    message = thrown_message(error) if isinstance(error, BaseException) else "rot/rut payout settle failed"
    failed: ExecutorResult = {"error": f"{message} (stage: {outcome.get('stage')})", "status": 500}
    if outcome.get("journalEntryId"):
      failed["partialPostedIds"] = {"journal_entry_id": outcome["journalEntryId"]}
    return failed
  log.info(
    "settle_rot_rut_payout committed",
    companyId=str(approval.company_id),
    operationType="settle_rot_rut_payout",
    transactionId=transaction_id,
    journalEntryId=outcome["journalEntryId"],
    requestCount=len(outcome["requests"]),
  )
  return {
    "data": {
      "transaction_id": transaction_id,
      "journal_entry_id": outcome["journalEntryId"],
      "amount": outcome["amount"],
      "request_ids": [request["id"] for request in outcome["requests"]],
      "request_statuses": [request["status"] for request in outcome["requests"]],
    }
  }


async def commit_link_rot_rut_payout_voucher(approval: Approval) -> ExecutorResult:
  """Attach a payout verifikat that already exists to its begäran. Books nothing."""
  entry_id, request_ids = approval.params.get("journal_entry_id"), string_list(approval.params.get("request_ids"))
  if not entry_id or not request_ids:
    return {"error": "journal_entry_id and request_ids are required", "status": 400}
  outcome = await link_rot_rut_payout_voucher(approval.session, approval.company_id, request_ids=request_ids, journal_entry_id=entry_id)
  if not outcome["ok"]:
    if outcome["kind"] == "code":
      return _en_refusal(outcome["code"], outcome.get("details"))
    error = outcome.get("error")
    return {"error": thrown_message(error) if isinstance(error, BaseException) else "rot/rut payout voucher link failed", "status": 500}
  log.info(
    "link_rot_rut_payout_voucher committed",
    companyId=str(approval.company_id),
    operationType="link_rot_rut_payout_voucher",
    journalEntryId=entry_id,
    requestCount=len(request_ids),
  )
  result = outcome["result"]
  return {
    "data": {
      "journal_entry_id": entry_id,
      "request_ids": request_ids,
      "already_linked": result["already_linked"],
      "rounding": result.get("rounding") or 0,
    }
  }


# ── Creating and editing ─────────────────────────────────────────────────────────────────────────────────────


async def commit_create_invoice(approval: Approval) -> ExecutorResult:
  """A customer invoice or a quote, from the same build the staging preview ran (build_staged_invoice), so what the approver saw is what gets
  written; or the register row of an invoice whose verifikat already exists (mode 'register_booked')."""
  if is_register_booked_invoice_params(approval.params):
    return await _register_booked_invoice(approval)
  session, company_id, params = approval.session, approval.company_id, approval.params
  customer_id = params.get("customer_id")
  customer, error = await read_row(
    session, f"SELECT * FROM customers WHERE {_BY_ID}", {"id": customer_id if isinstance(customer_id, str) and customer_id else None, "c": company_id}
  )
  if error is not None or customer is None:
    return {"error": "Customer not found: they may have been deleted.", "status": 404}

  staged = await build_staged_invoice(session, company_id=company_id, customer=customer, params=params)
  build = staged.build
  if not staged.ok or build is None:
    if staged.validation is not None:
      return first_issue_refusal(staged.validation, code=None)
    if build is not None and build.db_error is not None:
      return {"error": thrown_message(build.db_error) or "Database error", "status": 500}
    return registry_refusal((build.code if build else None) or "UNKNOWN_ERROR", data=build.details if build else None)
  fields = build.invoice_fields

  # Refused here rather than stored without a rate: the Bokför step refuses such an invoice anyway, when its number exists and the approver
  # has moved on. A missing rate booked 1:1 would understate ruta 05 and 10 by the whole difference.
  rate = fields.get("exchange_rate")
  if fields["currency"] != "SEK" and not (is_number(rate) and rate > 0):
    if is_exchange_rate_temporarily_unavailable(fields["currency"]):
      return exchange_rate_retry_later()
    return {"error": message_sv("INVOICE_FX_RATE_MISSING"), "status": 400}

  # A quote is numbered at insert, from its own OF-series.
  quote_number = None
  if staged.is_quote:
    try:
      async with session.begin_nested():
        quote_number = await generate_quote_number(session, company_id)
    except Exception as err:
      log.error("quote number could not be assigned on an approval", error=thrown_message(err))
    if not quote_number:
      return registry_refusal("INVOICE_CREATE_NUMBER_ASSIGN_FAILED", status=500) | {"status": 500}  # type: ignore[return-value]

  # Which bank account the customer pays to, by the same rule as the web and v1 routes.
  payee = await resolve_invoice_payee_choice(session, company_id, fields["currency"], staged.params.get("payment_cash_account_id"))
  if not payee.ok:
    refusal: ExecutorResult = {"error": message_sv(payee.code or "INVOICE_PAYEE_ACCOUNT_INVALID"), "status": 400}
    if payee.details:
      refusal["data"] = payee.details
    return refusal
  payee_fields = payee.fields or {}
  try:
    async with session.begin_nested():
      invoice = await insert_returning(
        session,
        "invoices",
        {
          "user_id": approval.user_id,
          "company_id": company_id,
          "invoice_number": quote_number,
          **fields,
          "quote_status": "open" if staged.is_quote else None,
          "paid_amount": 0,
          "payment_cash_account_id": payee_fields.get("payment_cash_account_id"),
          "payment_details": payee_fields.get("payment_details"),
        },
      )
      await insert_invoice_items(session, invoice["id"], build.items)
  except DBAPIError as err:
    return {"error": db_message(err), "status": 500}

  # invoice.created is for real invoices only: a quote is an offer, not a claim.
  if not staged.is_quote:
    await emit_invoice_created(approval, invoice)
  return {
    "data": {
      "invoice_id": invoice["id"],
      "invoice_number": invoice["invoice_number"] or quote_number,
      # Why the treatment is what it is (#2749, #2558), for an agent that approved it itself.
      **({"vat_warnings": build.warnings} if build.warnings else {}),
    }
  }


def _booked_refusal(outcome: BookedInvoiceRefusal | BookedSupplierInvoiceRefusal) -> ExecutorResult:
  return registry_refusal(outcome.code, fallback=outcome.message, data={"message_en": outcome.message, **(outcome.details or {})})


async def _register_booked_invoice(approval: Approval) -> ExecutorResult:
  """gnubok_register_booked_invoice (crm#1094): the invoice's register row, against the verifikat that already books it; no journal entry."""
  parsed, refused = parse_staged(RegisterBookedInvoiceParamsSchema, approval.params)
  if refused:
    return refused
  outcome = await register_booked_invoice(approval.session, approval.company_id, approval.user_id, parsed)
  if isinstance(outcome, BookedInvoiceRefusal):
    return _booked_refusal(outcome)
  return {
    "data": {
      "invoice_id": outcome.invoice_id,
      "invoice_number": parsed.invoice_number,
      "status": outcome.plan.status,
      "remaining_amount": outcome.plan.remaining_amount,
      "journal_entry_id": outcome.plan.voucher.journal_entry_id,
    }
  }


async def _register_booked_supplier_invoice(approval: Approval) -> ExecutorResult:
  parsed, refused = parse_staged(RegisterBookedSupplierInvoiceParamsSchema, approval.params)
  if refused:
    return refused
  outcome = await register_booked_supplier_invoice(approval.session, approval.company_id, approval.user_id, parsed)
  if isinstance(outcome, BookedSupplierInvoiceRefusal):
    return _booked_refusal(outcome)
  return {
    "data": {
      "supplier_invoice_id": outcome.supplier_invoice_id,
      # None when the supplier reuses the number: it is then the payment reference.
      "supplier_invoice_number": outcome.plan.supplier_invoice_number,
      "payment_reference": outcome.plan.payment_reference,
      "arrival_number": outcome.arrival_number,
      "status": outcome.plan.status,
      "remaining_amount": outcome.plan.remaining_amount,
      "journal_entry_id": outcome.plan.voucher.journal_entry_id,
    }
  }


_EDITED_COLUMNS: Final = (
  "id, status, invoice_number, journal_entry_id, is_self_billed, credited_invoice_id, quote_status, customer_id, document_type, invoice_date, due_date, "
  + "delivery_date, currency, your_reference, our_reference, invoice_marking, notes, payment_link_url, payment_link_auto, ore_rounding, default_dimensions, "
  + "deduction_personnummer_encrypted, deduction_personnummer_last4, vat_treatment_override, delivery_country"
)
_EDITED_ITEM_COLUMNS: Final = (
  "line_type, description, quantity, unit, unit_price, discount_percent, vat_rate, article_id, revenue_account, sales_order_item_id, deduction_type, "
  + "labor_hours, work_type, housing_designation, apartment_number, brf_org_number, accrual_period_start, accrual_period_end, accrual_balance_account, "
  + "dimensions"
)


async def _unknown_article(approval: Approval, items: list[dict[str, Any]]) -> ExecutorResult | None:
  """The foreign key proves that an article exists, not that it is this company's."""
  ids = list(dict.fromkeys(item["article_id"] for item in items if item.get("article_id")))
  if not ids:
    return None
  rows, error = await db.attempt(
    approval.session,
    lambda: db.rows(
      approval.session,
      "SELECT id FROM articles WHERE company_id = :c AND id = ANY (CAST(CAST(:ids AS text[]) AS uuid[]))",
      {"c": approval.company_id, "ids": ids},
    ),
  )
  if error is not None:
    return {"error": thrown_message(error), "status": 500}
  found = {row["id"] for row in rows or []}
  missing = next((id_ for id_ in ids if id_.lower() not in found), None)
  return {"error": f"Artikel {missing} finns inte i företaget", "status": 400} if missing else None


def _rewritten(existing: Mapping[str, Any], changes: Mapping[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
  """The draft as the builder reads it: the change over what is stored. The personnummer's place facts live on the lines, so the presence checks
  read the first deduction line's. An absent address or QR mode leaves the column alone; null clears it."""

  def kept(name: str) -> dict[str, Any]:
    value = changes[name] if changes.get(name) is not None else existing[name]
    return {} if value is None else {name: value}

  deduction: Mapping[str, Any] = next((item for item in items if item.get("deduction_type")), {})
  housing = {
    "deduction_housing_designation": deduction.get("housing_designation"),
    "deduction_apartment_number": deduction.get("apartment_number"),
    "deduction_brf_org_number": deduction.get("brf_org_number"),
  }
  stored = {name: existing[name] for name in ("payment_link_url", "payment_link_auto", "ore_rounding")}
  dimensions = changes.get("default_dimensions")
  return {
    "customer_id": existing["customer_id"],
    "invoice_date": changes.get("invoice_date") or existing["invoice_date"],
    "due_date": changes.get("due_date") or existing["due_date"],
    "delivery_date": changes.get("delivery_date", existing["delivery_date"]),
    "currency": existing["currency"],
    **kept("your_reference"),
    **kept("our_reference"),
    **kept("invoice_marking"),
    **kept("notes"),
    **{name: changes[name] for name in ("delivery_address", "qr_mode") if name in changes},
    **{name: value for name, value in {**stored, **housing}.items() if value is not None},
    "default_dimensions": dimensions if dimensions is not None else existing["default_dimensions"] or {},
    "items": items,
  }


async def commit_update_invoice(approval: Approval) -> ExecutorResult:
  """Rewrite a DRAFT invoice in place: header fields, or all of its lines. Staging is no lock, so the draft is checked again here and the update
  carries a status guard: a concurrent send becomes a 0-row update. Totals and VAT are the shared builder's; a header-only edit feeds the
  stored lines back through it, so a new invoice date recomputes the SEK values."""
  parsed, refused = parse_staged(UpdateInvoiceParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  session, company_id = approval.session, approval.company_id
  given = zod_output(parsed)
  invoice_id, changes = given["invoice_id"], given["changes"]
  existing, error = await read_row(session, f"SELECT {_EDITED_COLUMNS} FROM invoices WHERE {_BY_ID}", {"id": invoice_id, "c": company_id})
  if error is not None:
    return {"error": thrown_message(error), "status": 500}
  if existing is None:
    return {"error": "Invoice not found: it may have been deleted.", "status": 404}
  if not is_editable_invoice_draft(existing):
    return {
      "error": f"Fakturan är inte längre ett redigerbart utkast (status: {existing['status']}). Skickade eller bokförda fakturor rättas med kreditfaktura.",
      "status": 409,
    }
  # The customer is never changed here: the existing one decides the VAT rules.
  customer, error = await read_row(session, f"SELECT * FROM customers WHERE {_BY_ID}", {"id": existing["customer_id"], "c": company_id})
  if error is not None or customer is None:
    return {"error": "Customer not found: they may have been deleted.", "status": 404}

  items: list[dict[str, Any]] | None = changes.get("items")
  if items and (refused := await _unknown_article(approval, items)):
    return refused
  if not items:
    items, error = await db.attempt(
      session,
      lambda: db.rows(
        session, f"SELECT {_EDITED_ITEM_COLUMNS} FROM invoice_items WHERE invoice_id = CAST(:id AS uuid) ORDER BY sort_order", {"id": invoice_id}
      ),
    )
    if error is not None:
      return {"error": thrown_message(error), "status": 500}
  if not items:
    return {"error": "Fakturan saknar rader: minst en rad krävs.", "status": 400}

  build = await build_invoice_write.build_invoice_write_data(
    session,
    company_id=company_id,
    customer=customer,
    document_type=existing["document_type"] or "invoice",
    input_=_rewritten(existing, changes, items),
    # Stored as ciphertext only: an edit with deduction lines keeps it.
    existing_personnummer={"encrypted": existing["deduction_personnummer_encrypted"], "last4": existing["deduction_personnummer_last4"]}
    if existing["deduction_personnummer_encrypted"]
    else None,
    # A draft that stated its own VAT treatment (#2906) keeps it.
    existing_vat_override={"vat_treatment": existing["vat_treatment_override"], "delivery_country": existing["delivery_country"]},
  )
  if not build.ok:
    if build.db_error is not None:
      return {"error": thrown_message(build.db_error) or "Database error", "status": 500}
    refusal = registry_refusal(build.code or "UNKNOWN_ERROR", data=build.details)
    del refusal["errorCode"]
    return refusal

  updated, error = await db.attempt(
    session,
    lambda: update_returning(session, "invoices", dict(build.invoice_fields), {"id": invoice_id, "company_id": company_id, "status": "draft"}, "id"),
  )
  if error is not None:
    return {"error": thrown_message(error), "status": 500}
  if not updated:
    return {"error": "Fakturan är inte längre ett utkast: den har skickats eller bokförts efter att ändringen förbereddes.", "status": 409}
  replaced = await replace_invoice_items(session, invoice_id, build.items)
  if not replaced.ok:
    if replaced.stage == "guard":
      return {"error": replaced.message_sv or "", "errorCode": replaced.code or "INVOICE_UPDATE_DROPS_ORDER_LINK", "status": 409}
    message = pg_error_message(replaced.error) if replaced.error else ""
    return {"error": f"Fakturaraderna kunde inte skrivas om ({replaced.stage}): {message}", "status": 500}
  fields = build.invoice_fields
  return {
    "data": {
      "invoice_id": invoice_id,
      "invoice_number": existing["invoice_number"],
      **{name: fields.get(name) for name in ("subtotal", "vat_amount", "total")},
      "item_count": len(build.items),
      "items_replaced": bool(changes.get("items")),
      **({"vat_warnings": build.warnings} if build.warnings else {}),
    }
  }


# ── Payments ─────────────────────────────────────────────────────────────────────────────────────────────────


def _payment_account_refusal(refusal: PaymentAccountResult) -> ExecutorResult:
  """A payment_account that is none of the company's enabled cash accounts: nothing was written."""
  code = refusal.code or "INVOICE_PAID_PAYMENT_ACCOUNT_INVALID"
  available = (refusal.details or {}).get("available_payment_accounts") or []
  listed = f" Möjliga konton: {', '.join(available)}." if available else ""
  return {"error": message_sv(code) + listed, "errorCode": code, "status": 409}


async def _possible_duplicate(approval: Approval, invoice: Mapping[str, Any], payment_date: str) -> ExecutorResult | None:
  """An unlinked incoming bank row that looks like this payment: booking a parallel voucher would count the receipt twice. A failed detection
  never blocks a real payment."""
  name = (invoice.get("customer") or {}).get("name")
  if not name:
    return None
  remaining = invoice.get("remaining_amount")
  try:
    async with approval.session.begin_nested():
      candidates = await find_duplicate_payment_candidates_for_invoice(
        approval.session,
        company_id=approval.company_id,
        invoice={"customer_name": name, **{key: invoice.get(key) for key in ("invoice_number", "currency", "total", "total_sek", "exchange_rate")}},
        payment_amount=remaining if remaining is not None else invoice["total"],
        payment_date=payment_date,
      )
  except Exception as err:
    log.warning("duplicate-payment detection failed (continuing)", error=thrown_message(err))
    return None
  if not candidates:
    return None
  number = invoice["invoice_number"]
  # A row that is already a verifikat must not be "matched" (that books the money twice); it must be corrected.
  if any(candidate["match_reason"] == "already_booked" for candidate in candidates):
    return {
      "error": f"Möjlig dubbelbokning: banktransaktionen som ser ut att vara betalningen för faktura {number} är redan bokförd som en egen verifikation. "
      + "Bokför inte betalningen igen: rätta dubbelbokföringen i stället (vänd en av verifikationerna med storno och koppla underlaget till den som blir "
      + "kvar). Kör om med allow_duplicate=true bara om det verkligen är en separat betalning.",
      "status": 409,
    }
  return {
    "error": f"Möjlig dubbelbetalning: en obokförd banktransaktion ser ut att vara betalningen för faktura {number}. "
    + "Matcha banktransaktionen mot fakturan (gnubok_match_transaction_to_invoice) i stället för att bokföra en separat betalning. "
    + "Om det verkligen rör sig om en annan betalning, kör om med allow_duplicate=true.",
    "status": 409,
  }


def _settle_refusal(approval: Approval, settled: Mapping[str, Any], invoice_id: str) -> ExecutorResult:
  code, details = settled["code"], settled.get("details") or {}
  match code:
    case "SALE_FIRST_REFUSED":
      return sale_first_refusal_result(settled["refusal"])
    case "BOOKKEEPING_ERROR":
      raise settled["error"]
    case "UPDATE_FAILED":
      return {"error": "Failed to update invoice status", "status": 500}
    case "INVOICE_PAID_RACE":
      return {"error": "Invoice can only be marked as paid from a payable status (sent, overdue or partially paid)", "status": 409}
    case "INVOICE_PAID_NOT_PAYABLE":
      return {"error": "Kreditfakturor kan inte markeras som betalda.", "status": 409}
    case "INVOICE_PAID_BOOK_FAILED":
      reason = details.get("reason")
      if reason == "payment_row_insert_failed":
        # The driver's text stays on the server.
        log.error(
          "mark_invoice_paid: invoice_payments insert failed", invoiceId=invoice_id, companyId=str(approval.company_id), error=str(details.get("error"))
        )
        return {
          "error": "Betalningen kunde inte registreras i reskontran. Verifikationen har makulerats och fakturan har inte markerats som betald.",
          "status": 500,
        }
      if reason == "no_journal_entry_created":
        return {
          "error": "Betalningen kunde inte bokföras (ingen verifikation skapades: t.ex. stängd räkenskapsperiod). Fakturan har inte markerats som betald.",
          "status": 422,
        }
      said = get_error_message({"message": str(reason if reason is not None else "")}, context="invoice")
      return {"error": f"Betalningen kunde inte bokföras: {said} Fakturan har inte markerats som betald.", "status": 422}
    case _:
      return registry_refusal(code)


async def commit_mark_invoice_paid(approval: Approval) -> ExecutorResult:
  """Settle the whole outstanding amount through settle_invoice_payment, the write path the dashboard, v1 and the Stripe sync share."""
  session, company_id, params = approval.session, approval.company_id, approval.params
  invoice_id, force = params.get("invoice_id"), params.get("allow_duplicate") is True
  payment_date = params.get("payment_date") or today_iso_stockholm()
  # The account the staging call said the money landed on (crm#1823).
  named = params.get("payment_account")
  payment_account = named if isinstance(named, str) else None
  invoice = await load_invoice(approval, invoice_id)
  if invoice is None:
    return {"error": "Invoice not found", "status": 404}
  # A kreditfaktura: the refund paid back to the customer (Dr 1510 / Cr bank).
  if invoice.get("credited_invoice_id"):
    return await _credit_note_refund(approval, invoice, payment_date, force, payment_account)
  # 409: a state refusal, which the dispatcher records as rejected and not as failed.
  not_payable = await invoice_payable_refusal(session, company_id, invoice, payment_date)
  if not_payable:
    return {"error": message_sv(not_payable["code"], "Invoice is not payable."), "errorCode": not_payable["code"], "status": 409}
  if not force and (refused := await _possible_duplicate(approval, invoice, payment_date)):
    return refused
  booking = await load_booking_context(session, company_id)
  if not isinstance(booking, BookingContext):
    return booking

  # A legacy row without remaining_amount: derived from what is paid, since the full total would count a part payment twice.
  remaining = invoice.get("remaining_amount")
  payment_amount = remaining if remaining is not None else invoice["total"] - (invoice.get("paid_amount") or 0)
  # The named account, else the one the invoice asked to be paid to; checked again here, it may have been disabled since.
  settlement_account = await resolve_invoice_payment_account(session, company_id, invoice, payment_account)
  if not settlement_account.ok:
    return _payment_account_refusal(settlement_account)
  settled = await settle_invoice_payment(
    session,
    company_id,
    approval.user_id,
    invoice=invoice,
    payment_amount_in_invoice_currency=payment_amount,
    payment_date=payment_date,
    accounting_method=booking.accounting_method,
    entity_type=booking.entity_type,
    settlement_account_number=settlement_account.account,
    payment_source="manual",
    # The override goes in behandlingshistoriken with the voucher it produced.
    duplicate_guard_bypass={"user_id": approval.user_id, "actor_type": "user"} if force else None,
  )
  # A befarad kundförlust reserve the payment made unnecessary comes back (Dr 1519 / Cr 6352). Never raises.
  await release_doubtful_reserve_after_change(
    session, company_id, approval.user_id, {"invoiceId": str(invoice["id"]), "entryDate": payment_date, "trigger": "payment"}
  )
  if not settled["ok"]:
    return _settle_refusal(approval, settled, str(invoice["id"]))
  return {
    "data": {
      "status": settled["newStatus"],
      "remaining_amount": settled["newRemaining"],
      "journal_entry_id": settled["journalEntryId"],
      # The sale verifikat this payment booked first (defer_invoice_booking).
      **({"sale_journal_entry_id": settled["saleJournalEntryId"]} if settled.get("saleJournalEntryId") else {}),
    }
  }


async def _credit_note_refund(
  approval: Approval, credit_note: Mapping[str, Any], payment_date: str, force: bool, payment_account: str | None
) -> ExecutorResult:
  """The refund of a kreditfaktura: the whole amount the customer has tillgodo, out of the credit note's payee account."""
  account = await resolve_invoice_payment_account(approval.session, approval.company_id, credit_note, payment_account)
  if not account.ok:
    return _payment_account_refusal(account)
  refund = await refund_credit_note(
    approval.session,
    approval.company_id,
    approval.user_id,
    credit_note=credit_note,
    refund_date=payment_date,
    settlement_account_number=account.account,
    force=force,
  )
  if isinstance(refund, RefundRefusal):
    if refund.code == "BOOKKEEPING_ERROR" and refund.error:
      raise refund.error
    if refund.code == "DB_ERROR":
      log.error(
        "mark_invoice_paid: credit note refund read failed",
        companyId=str(approval.company_id),
        invoiceId=str(credit_note["id"]),
        error=thrown_message(refund.error) if refund.error else None,
      )
      return {"error": "Återbetalningen kunde inte registreras.", "status": 500}
    failure = describe_refund_failure(refund)
    return {"error": message_sv(failure["code"]), "errorCode": failure["code"], "status": failure["status"]}
  return {
    "data": {
      "refund": True,
      "refunded_amount": refund.amount,
      "owed_after": refund.owed_after,
      "paid_amount": refund.paid_amount,
      "journal_entry_id": refund.journal_entry_id,
    }
  }


# Refusals of a staged match that are a state of the books: a 409, and the user can stage the match again once the state has changed.
_MATCH_STATE_REFUSALS: Final = frozenset(
  ("MATCH_INVOICE_TX_ALREADY_LINKED", "MATCH_INVOICE_NOT_INVOICE_TYPE", "MATCH_INVOICE_CREDIT_NOTE", "MATCH_INVOICE_NOT_OPEN")
)


async def commit_match_transaction_invoice(approval: Approval) -> ExecutorResult:
  """The booking is book_customer_bank_match; this maps its outcome. Where the user chose to book an excess and a provider's fee goes with the
  amounts the approver saw, and a duplicate override is bound to the candidate detected now (issue #2294)."""
  params = approval.params

  def text_param(name: str) -> dict[str, Any]:
    return {name: params[name]} if isinstance(params.get(name), str) else {}

  args = {
    "transactionId": params.get("transaction_id"),
    "invoiceId": params.get("invoice_id"),
    "overpaymentAccount": text_param("overpayment_account").get("overpayment_account"),
    "overpaymentAmount": params.get("overpayment_amount"),
    "feeAccount": text_param("fee_account").get("fee_account"),
    "feeAmount": params.get("fee_amount"),
    "force": params.get("force") is True,
    "expectedJournalEntryId": text_param("expected_journal_entry_id").get("expected_journal_entry_id"),
    "overrideVia": "pending_operation_force",
  }
  outcome = await book_customer_bank_match(
    operation_context(approval, "match_transaction_invoice"), {key: value for key, value in args.items() if value is not None}
  )
  if not outcome["ok"]:
    return _match_refusal(outcome)
  return {
    "data": {
      "invoice_status": outcome["invoiceStatus"],
      "paid_amount": outcome["paidAmount"],
      "journal_entry_id": outcome["journalEntryId"],
      **({"overpayment": outcome["overpayment"]} if outcome.get("overpayment") else {}),
      **({"fee": outcome["fee"]} if outcome.get("fee") else {}),
      # The sale verifikat this match booked first (defer_invoice_booking).
      **({"sale_journal_entry_id": outcome["saleJournalEntryId"]} if outcome.get("saleJournalEntryId") else {}),
    }
  }


def _match_refusal(outcome: Mapping[str, Any]) -> ExecutorResult:
  code, details, error, posted = outcome["code"], outcome.get("details"), outcome.get("error"), outcome.get("partialPostedIds")
  if code in (ACCOUNTING_METHOD_UNREADABLE, ACCOUNTING_METHOD_MISSING):
    return accounting_method_refusal(code)
  # A chart the user can complete keeps the operation pending, whatever posted; any other error after the sale posted is a partial commit.
  if error:
    if posted and not isinstance(error, AccountsNotInChartError):
      raise PartialCommitError(f"match_transaction_invoice failed after booking the invoice's sale: {thrown_message(error)}", dict(posted), error)
    raise error
  refusal = registry_refusal(code, data=details)
  candidate = (details or {}).get("candidate")
  if candidate:
    refusal["error"] += f" (verifikat {candidate['voucher_label']}, {candidate['entry_date']})"
  elif already_booked := bank_row_already_booked_messages(code, details):
    refusal["error"] = already_booked["message_sv"]
  if code in _MATCH_STATE_REFUSALS:
    refusal["status"] = 409
  if posted:
    refusal["partialPostedIds"] = dict(posted)
  return refusal


def _voucher_link_result(outcome: LinkOutcome) -> ExecutorResult:
  if not outcome.ok or outcome.result is None:
    entry = get_error_entry(outcome.code or "")
    return {"error": entry.message_en if entry else outcome.code or "UNKNOWN_ERROR", "status": entry.http_status if entry else 500}
  result = outcome.result
  return {
    "data": {
      "invoice_status": result["invoiceStatus"],
      "paid_amount": result["paidAmount"],
      "remaining_amount": result["remainingAmount"],
      "payment_amount": result["paymentAmount"],
      "payment_id": result["paymentId"],
      "journal_entry_id": result["journalEntryId"],
      "reconciled_transaction_id": result["reconciledTransactionId"],
      # The sale or registration verifikat the link booked first (defer_invoice_booking), when it did.
      **({"sale_journal_entry_id": result["saleJournalEntryId"]} if result.get("saleJournalEntryId") else {}),
      **({"registration_journal_entry_id": result["registrationJournalEntryId"]} if result.get("registrationJournalEntryId") else {}),
    }
  }


async def commit_link_invoice_voucher(approval: Approval) -> ExecutorResult:
  params = approval.params
  invoice_id, entry_id, amount = params.get("invoice_id"), params.get("journal_entry_id"), params.get("amount")
  if not invoice_id or not entry_id:
    return {"error": "invoice_id and journal_entry_id are required", "status": 400}
  # Read as "no share stated" it would settle another amount than the approver was shown.
  if amount is not None and not is_number(amount):
    return {"error": "amount must be a number", "status": 400}
  # Only a faktura carries a receivable to settle; the link itself validates the status only.
  row, _ = await read_row(approval.session, f"SELECT document_type FROM invoices WHERE {_BY_ID}", {"id": invoice_id, "c": approval.company_id})
  if row and row["document_type"] and row["document_type"] != "invoice":
    return registry_refusal("MATCH_INVOICE_NOT_INVOICE_TYPE") | {"status": 409}  # type: ignore[return-value]
  return _voucher_link_result(
    await link_invoice_to_voucher(
      approval.session,
      approval.user_id,
      approval.company_id,
      invoice_id=invoice_id,
      journal_entry_id=entry_id,
      notes=params.get("notes"),
      amount=amount,
    )
  )


async def commit_link_supplier_invoice_voucher(approval: Approval) -> ExecutorResult:
  params = approval.params
  invoice_id, entry_id, amount = params.get("supplier_invoice_id"), params.get("journal_entry_id"), params.get("amount")
  if not invoice_id or not entry_id:
    return {"error": "supplier_invoice_id and journal_entry_id are required", "status": 400}
  if amount is not None and not is_number(amount):
    return {"error": "amount must be a number", "status": 400}
  return _voucher_link_result(
    await link_supplier_invoice_to_voucher(
      approval.session,
      approval.user_id,
      approval.company_id,
      supplier_invoice_id=invoice_id,
      journal_entry_id=entry_id,
      notes=params.get("notes"),
      amount=amount,
    )
  )


# ── Supplier invoices ────────────────────────────────────────────────────────────────────────────────────────


async def commit_approve_supplier_invoice(approval: Approval) -> ExecutorResult:
  """The approving person attests, under the company's attest policy. In a bulk approval the registrant hears once, for all of them."""
  invoice_id = approval.params.get("supplier_invoice_id")
  if not invoice_id:
    return {"error": "supplier_invoice_id is required", "status": 400}
  outcome = await approve_supplier_invoice(
    operation_context(approval, "approve_supplier_invoice"), invoice_id, source="mcp", decisions=approval.attest_decisions
  )
  if not outcome.ok:
    if outcome.code == "SI_APPROVE_NOT_REGISTERED" and (outcome.details or {}).get("reason") == "race":
      return {"error": "Fakturan godkändes av någon annan medan operationen väntade", "status": 409}
    return registry_refusal(outcome.code or "UNKNOWN_ERROR")
  invoice, attest = outcome.data["invoice"], outcome.data["attest"]
  return {
    "data": {
      "supplier_invoice_id": invoice_id,
      "status": invoice["status"],
      "approved_at": invoice.get("approved_at"),
      "attested": bool(outcome.data["approved"] or invoice.get("approved_at")),
      "attest_remaining_user_ids": attest["remaining"],
    }
  }


def _named_in(message: str, kind: str, fallback: str) -> str:
  """The column or constraint a Postgres message names; the error's `details`, which echoes the row, is never forwarded."""
  _, found, rest = message.partition(f'{kind} "')
  return rest.partition('"')[0] if found else fallback


def _input_violation(error: BaseException | None) -> str | None:
  """A not-null or check violation on the supplier invoice's insert, in Swedish."""
  match sqlstate(error):
    case "23502":
      return f"Fältet {_named_in(db_message(error), 'column', 'okänd kolumn')} saknas och får inte vara tomt (23502)." if error else None
    case "23514":
      return f"Ett värde bryter mot villkoret {_named_in(db_message(error), 'constraint', 'okänt villkor')} (23514)." if error else None
    case _:
      return None


def _conversion_failure(outcome: Any, inbox_item_id: str) -> ExecutorResult:
  """A refused conversion, or the invoice a repeated commit already made: a retry must not make a second leverantörsfaktura for the same row."""
  details = outcome.details or {}
  if outcome.code == "INBOX_ITEM_ALREADY_CONVERTED":
    return {"data": {"supplier_invoice_id": details.get("supplier_invoice_id"), "inbox_item_id": inbox_item_id, "idempotent": True}}
  if outcome.code in (ACCOUNTING_METHOD_UNREADABLE, ACCOUNTING_METHOD_MISSING):
    return accounting_method_refusal(outcome.code)
  # Resolved before an ankomstnummer is drawn, so the operation stays approvable.
  if details.get("temporary"):
    return exchange_rate_retry_later()
  if is_bookkeeping_error(outcome.error):
    raise outcome.error
  if violation := _input_violation(outcome.error):
    code = "SI_CREATE_INVALID_INPUT"
    return {"error": f"{message_sv(code, 'Ogiltig kombination av fakturafält.')} {violation}", "errorCode": code, "status": 400}
  entry = get_error_entry(outcome.code)
  if outcome.code == "UNKNOWN_ERROR" or entry is None:
    error = thrown_message(outcome.error) if outcome.error else None
    log.error("Failed to register a supplier invoice from the inbox", inboxItemId=inbox_item_id, error=error)
    return {"error": "Failed to create supplier invoice", "status": 500}
  refusal = registry_refusal(outcome.code, data=outcome.details)
  if outcome.message_sv is not None:
    refusal["error"] = outcome.message_sv
  elif invalid := si_create_invalid_input_messages(outcome.details):
    refusal["error"] = invalid["message_en"]
  return refusal


async def commit_create_supplier_invoice_from_inbox(approval: Approval) -> ExecutorResult:
  """The conversion the dashboard and v1 run, on what was staged (staged_conversion); or the register row of an invoice whose verifikat already
  exists (mode 'register_booked')."""
  if is_register_booked_invoice_params(approval.params):
    return await _register_booked_supplier_invoice(approval)
  staged = staged_conversion(approval.params)
  if not staged.ok or staged.inbox_item_id is None or staged.body is None:
    entry = get_error_entry(staged.code) if staged.code else None
    refusal: ExecutorResult = {
      "error": staged.error or (entry.message_sv if entry else "Invalid staged conversion"),
      "status": entry.http_status if entry else 400,
    }
    if staged.code:
      refusal["errorCode"] = staged.code
    return refusal
  outcome = await convert_inbox_item_to_supplier_invoice(
    operation_context(approval, "create_supplier_invoice_from_inbox"), staged.inbox_item_id, staged.body, approved_total=staged.approved_total
  )
  if not outcome.ok:
    return _conversion_failure(outcome, staged.inbox_item_id)
  return {
    "data": {
      "supplier_invoice_id": outcome.data["invoice"]["id"],
      "inbox_item_id": staged.inbox_item_id,
      "registration_journal_entry_id": outcome.data["registration_journal_entry_id"],
      "arrival_number": outcome.data["invoice"]["arrival_number"],
      # Why a payment of it waits, as the dashboard and v1 doors say it.
      **({"warnings": outcome.warnings} if outcome.warnings else {}),
    }
  }


async def commit_credit_supplier_invoice(approval: Approval) -> ExecutorResult:
  """Only what gnubok_credit_supplier_invoice stages is passed on: the inbox item and the credit note's date (crm#1733), so the approval books on
  the date the preview showed."""
  params = approval.params
  invoice_id = params.get("supplier_invoice_id")
  if not invoice_id:
    return {"error": "supplier_invoice_id is required", "status": 400}
  parsed = safe_parse(CreditSupplierInvoiceInputSchema, {name: params[name] for name in ("inbox_item_id", "credit_date") if isinstance(params.get(name), str)})
  if not parsed.success:
    return {"error": parsed.error.issues[0].message, "errorCode": "VALIDATION_ERROR", "status": 400}
  outcome = await credit_supplier_invoice(operation_context(approval, "credit_supplier_invoice"), invoice_id, zod_output(parsed.data))
  if not outcome.ok:
    if outcome.error:
      raise outcome.error
    refusal = registry_refusal(outcome.code or "UNKNOWN_ERROR", data=outcome.details)
    if outcome.message_sv:
      refusal["error"] = outcome.message_sv
    # accounted#58: the deferred original was booked before the credit failed.
    if outcome.partial_posted_ids:
      refusal["partialPostedIds"] = outcome.partial_posted_ids
    return refusal
  data = outcome.data
  original = data.get("original_journal_entry_id")
  return {
    "data": {
      "credit_note_id": data["credit_note"]["id"],
      "journal_entry_id": data["journal_entry_id"],
      # accounted#58: the deferred original was booked first, on its own date.
      **({"original_journal_entry_id": original} if original else {}),
      "document_id": data["document_id"],
      "inbox_item_id": data["inbox_item_id"],
      **({"warnings": outcome.warnings} if outcome.warnings else {}),
    }
  }


# ── Crediting, deleting, converting ──────────────────────────────────────────────────────────────────────────


async def commit_credit_invoice(approval: Approval) -> ExecutorResult:
  """The credit every door runs: the mirrored credit note, the reversing verifikat and only then the original flipped to 'credited'."""
  invoice_id = approval.params.get("invoice_id")
  if not invoice_id:
    return {"error": "invoice_id is required", "status": 400}
  result = await credit_invoice(
    approval.session,
    company_id=approval.company_id,
    user_id=approval.user_id,
    log=log,
    invoice_id=invoice_id,
    reason=approval.params.get("reason"),
  )
  if result.ok:
    original = result.original_journal_entry_id
    return {
      "data": {
        "credit_note_id": result.credit_note_id,
        "journal_entry_id": result.journal_entry_id,
        # accounted#45: the deferred original was booked first, on its own date.
        **({"original_journal_entry_id": original} if original else {}),
        "warning": CREDIT_NOTE_NOT_DELIVERED["message"],
      }
    }
  code = result.code or "UNKNOWN_ERROR"
  if code == "UNKNOWN_ERROR":
    raise result.error or RuntimeError("credit_invoice failed")
  refusal = registry_refusal(code, data=result.details)
  if result.failures:
    refusal["error"] = " ".join(failure.reason for failure in result.failures)
  # A verifikat posted but a later step did not finish. A credit staged again completes it.
  if result.posted_ids:
    return {
      "error": refusal["error"],
      "errorCode": code,
      "status": refusal["status"] if get_error_entry(code) else 500,
      "partialPostedIds": result.posted_ids,
    }
  # The original was credited (or deleted) since staging.
  refusal["status"] = {"INVOICE_CREDIT_ORIGINAL_NOT_FOUND": 404, "INVOICE_CREDIT_ALREADY_CREDITED": 409}.get(code, refusal["status"])
  return refusal


async def commit_delete_draft_invoice(approval: Approval) -> ExecutorResult:
  """An unnumbered draft is deleted, a numbered one makulerad with its number kept. The staged expected_invoice_number pins the approved OUTCOME:
  a draft numbered since staging is refused instead of silently going from a delete to a makulering."""
  params = approval.params
  invoice_id = params.get("invoice_id")
  if not invoice_id:
    return {"error": "invoice_id is required", "status": 400}
  pinned = {"expected_invoice_number": params["expected_invoice_number"]} if "expected_invoice_number" in params else {}
  result = await delete_draft_invoice(approval.session, company_id=approval.company_id, user_id=approval.user_id, invoice_id=invoice_id, **pinned)
  if result.ok:
    done = {"deleted": True} if result.outcome == "deleted" else {"cancelled": True, "invoice_number": result.invoice_number}
    return {"data": {"invoice_id": invoice_id, **done}}
  code = result.code or "INVOICE_DELETE_FAILED"
  match code:
    case "INVOICE_NOT_FOUND":
      return {"error": "Invoice not found", "errorCode": code, "status": 404}
    case "INVOICE_DELETE_NOT_DRAFT":
      return {
        "error": f"Only draft invoices can be deleted (status: {result.current_status}). Issued invoices are immutable: use gnubok_credit_invoice instead.",
        "errorCode": code,
        "status": 409,
      }
    case "INVOICE_CANCEL_RACE":
      number = result.current_invoice_number
      return {
        "error": f"Invoice changed after staging: the draft was finalized and now carries number {number}, so the approved hard delete no longer "
        + "applies. Stage the deletion again to makulera it instead."
        if number is not None
        else "Invoice was finalized or modified concurrently and could not be removed. Re-read it and stage again if it is still a draft.",
        "errorCode": code,
        "status": 409,
      }
    case _:
      return {"error": f"Failed to remove draft invoice: {(result.cause or {}).get('message')}", "errorCode": code, "status": 500}


async def commit_convert_invoice(approval: Approval) -> ExecutorResult:
  """A proforma or quote to an invoice, or (target 'order') to a draft kundorder. percent or amount bills a part of a quote (crm#1196), resolved
  again here against the invoices that exist at approval."""
  session, params = approval.session, approval.params
  invoice_id = params.get("invoice_id")
  if not invoice_id:
    return {"error": "invoice_id is required", "status": 400}
  if params.get("target") == "order":
    converted = await convert_to_sales_order(session, company_id=approval.company_id, user_id=approval.user_id, invoice_id=invoice_id)
    if not converted.ok or converted.order is None:
      return sales_order_failure(converted)
    return {"data": {"sales_order_id": converted.order["id"], "order_number": converted.order["order_number"]}}

  parsed = safe_parse(ConvertQuotePartSchema, {name: params[name] for name in ("percent", "amount") if name in params})
  if not parsed.success:
    return {"error": "percent must be above 0 and at most 100, amount above 0, and not both", "errorCode": "VALIDATION_ERROR", "status": 400}
  given = zod_output(parsed.data)
  part = QuoteInvoicePart(**given) if given else None
  result = await convert_to_invoice(session, user_id=approval.user_id, company_id=approval.company_id, source_id=invoice_id, part=part)
  if result.ok and result.invoice is not None:
    return {"data": {"invoice_id": result.invoice["id"], "invoice_number": result.invoice["invoice_number"]}}
  code = result.code or "INVOICE_CONVERT_FAILED"
  if code == "INVOICE_CONVERT_FAILED":
    cause = result.cause
    message = cause.get("message") if isinstance(cause, Mapping) else thrown_message(cause) if isinstance(cause, BaseException) else None
    return {"error": message or message_sv(code), "errorCode": code, "status": 500}
  if code == "INVOICE_NUMBER_SERIES_BEHIND":
    return {"error": result.message_sv or message_sv(code), "errorCode": code, "status": 409}
  return registry_refusal(code)


# ── The daily batches ────────────────────────────────────────────────────────────────────────────────────────


def _batch_result(batch: Mapping[str, Any]) -> ExecutorResult:
  return {"data": batch["data"]} if batch["ok"] else {"error": batch["message"], "errorCode": batch["code"], "status": batch["status"]}


async def commit_collections_batch(approval: Approval) -> ExecutorResult:
  return _batch_result(
    await commit_collections_daily_batch(
      approval.session,
      company_id=approval.company_id,
      user_id=approval.user_id,
      operation_id=approval.id,
      params=approval.params,
      user_label=approval.user_email or (approval.actor.label if approval.actor else None),
    )
  )


async def commit_reminder_batch(approval: Approval) -> ExecutorResult:
  return _batch_result(
    await commit_reminder_daily_batch(
      approval.session, company_id=approval.company_id, user_id=approval.user_id, operation_id=approval.id, params=approval.params
    )
  )
