# ruff: noqa: E501 (the operations' prose, verbatim)
"""The deferred "Bokför" operations (port of src/lib/operations/invoice-booking.ts): a company with defer_invoice_booking sends customer
invoices and registers supplier invoices without a verifikat, and books them later with this explicit step. The rules live in
api.invoices.book_service and api.supplier_invoices.book_service, shared with the dashboard's routes."""

from collections.abc import Mapping
from dataclasses import replace
from math import isfinite
from typing import Annotated, Any, Literal

from pydantic import Field

from api.common.format import format_amount
from api.common.js_error import is_number
from api.common.zod import OMIT, ZInt, ZNumber, ZodModel, ZString, js_trim, max_len, min_len, uuid
from api.invoices.book_service import BULK_BOOK_MAX_INVOICES, Outcome, book_invoice, bulk_book_invoices
from api.operations.books import books_context, books_outcome
from api.operations.types import (
  Fields,
  Operation,
  OperationContext,
  OperationDocs,
  OperationHttpBinding,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  fixed_title,
)
from api.supplier_invoices.book_service import book_supplier_invoice

type _Uuid = Annotated[ZString, uuid()]

_META = {"request_id": "req_…", "api_version": "2026-05-12"}

_PERIOD_LOCKED_PITFALL = "A locked or closed period, or an invoice date on or before the company lock date (bookkeeping_locked_through), answers 400 PERIOD_LOCKED with details.reason, details.fiscal_period_id and details.invoice_date. Nothing is generated, so no voucher number is spent: unlock the period (only if the user asked for that correction) and retry."


class BookInvoiceInput(ZodModel):
  invoice_id: _Uuid = Field(description="The customer invoice id, from GET /invoices.")


class BulkBookInvoicesInput(ZodModel):
  invoice_ids: Annotated[list[_Uuid], min_len(1), max_len(BULK_BOOK_MAX_INVOICES)] = Field(
    description=f"Customer invoice ids, 1 to {BULK_BOOK_MAX_INVOICES}. Duplicates are processed once."
  )


class BookSupplierInvoiceInput(ZodModel):
  supplier_invoice_id: _Uuid = Field(description="The supplier invoice id, from GET /supplier-invoices.")


class _BookedInvoice(ZodModel):
  id: _Uuid
  invoice_number: ZString | None
  status: ZString
  invoice_date: ZString
  due_date: ZString | None
  currency: ZString
  total: ZNumber
  journal_entry_id: _Uuid | None


class BookedInvoiceOutput(ZodModel):
  invoice: _BookedInvoice
  journal_entry_id: _Uuid


class _BulkBookItem(ZodModel):
  id: ZString
  status: Literal["booked", "failed"]
  journal_entry_id: ZString | None = None
  error_code: ZString = OMIT
  error: ZString = OMIT


class _BulkBookSummary(ZodModel):
  total: ZInt
  booked: ZInt
  failed: ZInt


class BulkBookedInvoicesOutput(ZodModel):
  results: list[_BulkBookItem]
  summary: _BulkBookSummary


class _BookedSupplierInvoice(ZodModel):
  id: _Uuid
  arrival_number: ZNumber | None
  supplier_invoice_number: ZString | None
  status: ZString
  invoice_date: ZString
  due_date: ZString | None
  currency: ZString
  total: ZNumber
  registration_journal_entry_id: _Uuid | None


class BookedSupplierInvoiceOutput(ZodModel):
  supplier_invoice: _BookedSupplierInvoice
  journal_entry_id: _Uuid


def _public(model: type[ZodModel], row: Mapping[str, Any]) -> Fields:
  return {name: row.get(name) for name in model.model_fields}


def _outcome(outcome: Outcome) -> OperationOutcome:
  return OperationOutcome(
    ok=outcome.ok,
    data=outcome.data,
    dry_run=outcome.dry_run,
    preview=outcome.preview,
    warnings=outcome.warnings or None,
    code=outcome.code,
    details=outcome.details,
    error=outcome.error,
    message_sv=outcome.message_sv,
  )


async def _book(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = _outcome(
    await book_invoice(ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, log=ctx.log, invoice_id=input_["invoice_id"], dry_run=dry_run)
  )
  if not outcome.ok or outcome.dry_run:
    return outcome
  booked = {"invoice": _public(_BookedInvoice, outcome.data["invoice"]), "journal_entry_id": outcome.data["journal_entry_id"]}
  return replace(outcome, data=booked)


async def _bulk_book(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return _outcome(
    await bulk_book_invoices(ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, log=ctx.log, ids=input_["invoice_ids"], dry_run=dry_run)
  )


async def _book_supplier(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await book_supplier_invoice(books_context(ctx), input_["supplier_invoice_id"], dry_run=dry_run)
  return books_outcome(
    outcome,
    lambda booked: {"supplier_invoice": _public(_BookedSupplierInvoice, booked["supplier_invoice"]), "journal_entry_id": booked["journal_entry_id"]},
  )


def _bulk_book_title(input_: Fields, _preview: Fields | None = None) -> str:
  ids = input_.get("invoice_ids")
  count = len(set(ids)) if isinstance(ids, list) else 0
  return "Bokför 1 kundfaktura" if count == 1 else f"Bokför {count} kundfakturor"


def _named(value: Any) -> str | None:
  return js_trim(value) or None if isinstance(value, str) else None


def book_supplier_invoice_title(preview: Fields | None = None) -> str:
  """The approval title from the dry run's preview: "Bokför leverantörsfaktura 55012 (Leverantör AB, 6 250,00 SEK)", so an approver with
  four of them can tell them apart. Parts the preview lacks are left out, never guessed."""
  shown = preview or {}
  number, supplier, total = _named(shown.get("supplier_invoice_number")), _named(shown.get("supplier_name")), shown.get("total")
  amount = f"{format_amount(total)} {_named(shown.get('currency')) or 'SEK'}" if total is not None and is_number(total) and isfinite(total) else None
  details = ", ".join(part for part in (supplier, amount) if part is not None)
  return f"Bokför leverantörsfaktura{f' {number}' if number else ''}{f' ({details})' if details else ''}"


INVOICES_BOOK = Operation(
  id="invoices.book",
  kind="write",
  scope="invoices:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Book a sent customer invoice that was issued without a verifikat (the deferred Bokför step).",
    description="For companies with defer_invoice_booking=true (Registrera men bokför inte): :send and :mark-sent issue the invoice without posting anything, and this step posts the revenue verifikat afterwards (Debit 1510 Kundfordringar / Credit revenue per VAT rate + utgående moms; ROT/RUT share on 1513; periodiserade lines on 29xx or 17xx with their schedules). Dated on the invoice date. An upplupen intäkt (17xx line, months before the invoice month) books each month of its period on the last day of that month right after; a month that cannot take the entry refuses the booking with INVOICE_ACCRUED_INCOME_PERIOD_LOCKED before anything is posted. The invoice is claimed with a compare-and-set, so a concurrent book, payment or credit cancels this entry instead of double-posting. The delivered PDF, if archived at send, is linked to the verifikat. Idempotent. Dry-runnable: the dry run previews the exact lines and writes nothing.",
    use_when="A customer invoice is sent or overdue, has no journal_entry_id, and the company books invoices in a separate step (defer_invoice_booking), typically after someone has checked the kontering.",
    do_not_use_for="Drafts (issue them with :send or :mark-sent first), paid or partially paid invoices (a payment books the sale first through this step; a kontantmetoden payment books the whole sale), credit notes, quotes, proformas or delivery notes, or any invoice under kontantmetoden (booked at payment).",
    pitfalls=(
      "An invoice that already has a journal_entry_id answers 400 INVOICE_BOOK_ALREADY_BOOKED.",
      "Status other than sent or overdue answers 400 INVOICE_BOOK_INVALID_STATUS with details.currentStatus.",
      "Under kontantmetoden answers 400 INVOICE_BOOK_CASH_METHOD: nothing books before payment.",
      _PERIOD_LOCKED_PITFALL,
      "No open fiscal year covering the invoice date answers 400 INVOICE_BOOK_NO_FISCAL_PERIOD: create the räkenskapsår first.",
      "A posted verifikat is permanent: undo a wrong booking with storno (POST /journal-entries/{id}/reverse), never by editing.",
      "Settling an unbooked invoice (mark-paid, a bank match, a samlingsbetalning, a link to an existing verifikat) runs this step first and refuses the payment with its code when it refuses: there is no need to call it before recording a payment, and no way to pay around it.",
    ),
    example={
      "response": {
        "data": {
          "invoice": {
            "currency": "SEK",
            "due_date": "2026-10-10",
            "id": "7d1e…",
            "invoice_date": "2026-09-10",
            "invoice_number": "F-1042",
            "journal_entry_id": "9a0b…",
            "status": "sent",
            "total": 12500,
          },
          "journal_entry_id": "9a0b…",
        },
        "meta": _META,
      }
    },
  ),
  input=BookInvoiceInput,
  output=BookedInvoiceOutput,
  error_codes=(
    "INVOICE_NOT_FOUND",
    "INVOICE_BOOK_ALREADY_BOOKED",
    "INVOICE_BOOK_NOT_BOOKABLE",
    "INVOICE_BOOK_INVALID_STATUS",
    "INVOICE_BOOK_CASH_METHOD",
    "PERIOD_LOCKED",
    "INVOICE_BOOK_NO_FISCAL_PERIOD",
    "INVOICE_ACCRUED_INCOME_PERIOD_INVALID",
    "INVOICE_ACCRUED_INCOME_PERIOD_LOCKED",
    "INVOICE_DEFERRED_INCOME_PERIOD_PAST",
    "INVOICE_BOOK_CONFLICT",
    "INVOICE_BOOK_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/invoices/:id/book", path_params={"id": "invoice_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_book_invoice",
    title="Book Customer Invoice",
    description="Stage the deferred Bokför step for a sent customer invoice that has no verifikat yet (defer_invoice_booking companies). The preview shows the exact revenue lines. Refused for drafts, paid invoices, kontantmetoden and locked periods.",
    keywords=(
      "bokför faktura",
      "bokför kundfaktura",
      "registrera men bokför inte",
      "obokförd faktura",
      "defer_invoice_booking",
    ),
    stage=OperationStage(pending_type="book_invoice", title=fixed_title("Bokför kundfaktura")),
  ),
  run=_book,
)

INVOICES_BULK_BOOK = Operation(
  id="invoices.bulk-book",
  kind="write",
  scope="invoices:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Book many customer invoices in one call, each with its own outcome.",
    description="The bulk Bokför of the invoice list. Per invoice id (at most 200, duplicates processed once): a sent or overdue invoice without a verifikat gets the same revenue verifikat as POST /invoices/{id}/book; a draft is issued and booked like :mark-sent (F-series number allocated, marked sent WITHOUT email, verifikat posted, PDF archived, invoice.sent emitted), but only when the company books at issue: under defer_invoice_booking a draft fails with INVOICE_BOOK_DEFERRED_DRAFT and is not touched. Partial success: items are booked one by one in order, a failed item never stops the others and never undoes the ones before it, and the answer is 200 with one result per unique id plus a summary. Only whole-batch preconditions fail the request (kontantmetoden, unreadable settings). Idempotent. Dry-runnable: the dry run answers per item what would happen, with the lines, and writes nothing.",
    use_when="Several invoices are waiting to be booked (the unbooked list, or MCP-created drafts in a company that books at issue) and the user wants them booked together.",
    do_not_use_for="Sending invoices to customers (no email is sent here: use :send), paid invoices, credit notes, or kontantmetoden companies.",
    pitfalls=(
      "Check data.summary.failed and each data.results[].error_code: a 200 does not mean every invoice was booked.",
      "Under kontantmetoden the whole request answers 400 INVOICE_BOOK_CASH_METHOD.",
      "Per-item codes mirror POST /invoices/{id}/book (INVOICE_NOT_FOUND, INVOICE_BOOK_ALREADY_BOOKED, INVOICE_BOOK_INVALID_STATUS, INVOICE_BOOK_NOT_BOOKABLE, INVOICE_BOOK_DEFERRED_DRAFT, PERIOD_LOCKED, INVOICE_BOOK_NO_FISCAL_PERIOD, INVOICE_BOOK_CONFLICT) plus the issuance codes for drafts (INVOICE_SEND_PAYMENT_ACCOUNT_MISSING, INVOICE_SEND_VAT_NUMBER_MISSING, INVOICE_SEND_SELLER_ADDRESS_MISSING, INVOICE_SEND_BUYER_ADDRESS_MISSING, INVOICE_MARK_SENT_*).",
      "A draft that is issued consumes its F-number even if a later step fails; a locked period is checked first, so a lock never costs a number.",
      "A retried call with a new Idempotency-Key is safe: booked invoices answer INVOICE_BOOK_ALREADY_BOOKED per item.",
    ),
    example={
      "request": {"invoice_ids": ["7d1e…", "8e2f…"]},
      "response": {
        "data": {
          "results": [
            {"id": "7d1e…", "journal_entry_id": "9a0b…", "status": "booked"},
            {
              "error": "Endast skickade eller förfallna fakturor kan bokföras i efterhand.",
              "error_code": "INVOICE_BOOK_INVALID_STATUS",
              "id": "8e2f…",
              "status": "failed",
            },
          ],
          "summary": {"booked": 1, "failed": 1, "total": 2},
        },
        "meta": _META,
      },
    },
  ),
  input=BulkBookInvoicesInput,
  output=BulkBookedInvoicesOutput,
  error_codes=(
    "INVOICE_BOOK_CASH_METHOD",
    "INVOICE_SEND_COMPANY_SETTINGS_MISSING",
    "INTERNAL_ERROR",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/invoices/bulk-book"),
  mcp=OperationMcpBinding(
    name="gnubok_bulk_book_invoices",
    title="Bulk Book Customer Invoices",
    description="Stage one Bokför for up to 200 customer invoices: sent unbooked ones get their revenue verifikat, drafts are issued (no email) and booked when the company books at issue. Each invoice reports its own result; failures never stop the rest.",
    keywords=(
      "bokför fakturor",
      "bokför alla",
      "massbokför",
      "obokförda fakturor",
      "bokför valda",
    ),
    stage=OperationStage(pending_type="bulk_book_invoices", title=_bulk_book_title),
  ),
  run=_bulk_book,
)

SUPPLIER_INVOICES_BOOK = Operation(
  id="supplier-invoices.book",
  kind="write",
  scope="suppliers:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Book a registered supplier invoice that was registered without a verifikat (the deferred Bokför step).",
    description="For companies with defer_invoice_booking=true (Registrera men bokför inte): POST /supplier-invoices registers the invoice without posting anything, and this step posts the registration verifikat afterwards (Debit cost accounts per line + 2641 ingående moms, or fiktiv moms for reverse charge; Credit 2440 Leverantörsskulder; periodiserade lines on 17xx or 29xx with their schedules). Dated on the invoice date. An upplupen kostnad (29xx line) books each month of its period on the last day of that month right after; a month that cannot take the entry refuses the booking with SI_ACCRUED_COST_PERIOD_LOCKED before anything is posted. The invoice is claimed with a compare-and-set, so a concurrent book, payment or credit cancels this entry instead of double-posting. The retained source document is anchored to the verifikat. Idempotent. Dry-runnable: the dry run previews the exact lines and writes nothing.",
    use_when="A supplier invoice is registered, approved or overdue, has no registration_journal_entry_id, and the company books supplier invoices in a separate step (defer_invoice_booking).",
    do_not_use_for="Paid or partially paid invoices (a payment books the registration first through this step; a kontantmetoden payment books the whole invoice), credit notes, or any supplier invoice under kontantmetoden (booked at payment via :mark-paid).",
    pitfalls=(
      "An invoice that already has a registration_journal_entry_id answers 400 SI_BOOK_ALREADY_BOOKED.",
      "Status other than registered, approved or overdue answers 400 SI_BOOK_INVALID_STATUS with details.currentStatus.",
      "Under kontantmetoden answers 400 SI_BOOK_CASH_METHOD.",
      _PERIOD_LOCKED_PITFALL,
      "No open fiscal year covering the invoice date answers 400 SI_BOOK_NO_FISCAL_PERIOD.",
      "Booking does not attest the invoice: :approve is a separate step and may come before or after.",
      "Settling an unbooked invoice (mark-paid, a bank match, a samlingsbetalning, a link to an existing verifikat) runs this step first and refuses the payment with its code when it refuses: there is no need to call it before paying, and no way to pay around it.",
    ),
    example={
      "response": {
        "data": {
          "journal_entry_id": "6d7e…",
          "supplier_invoice": {
            "arrival_number": 118,
            "currency": "SEK",
            "due_date": "2026-10-03",
            "id": "3b4c…",
            "invoice_date": "2026-09-03",
            "registration_journal_entry_id": "6d7e…",
            "status": "approved",
            "supplier_invoice_number": "55012",
            "total": 6250,
          },
        },
        "meta": _META,
      }
    },
  ),
  input=BookSupplierInvoiceInput,
  output=BookedSupplierInvoiceOutput,
  error_codes=(
    "SI_NOT_FOUND",
    "SI_BOOK_ALREADY_BOOKED",
    "SI_BOOK_NOT_BOOKABLE",
    "SI_BOOK_INVALID_STATUS",
    "SI_BOOK_CASH_METHOD",
    "PERIOD_LOCKED",
    "SI_BOOK_NO_FISCAL_PERIOD",
    "SI_ACCRUED_COST_PERIOD_INVALID",
    "SI_ACCRUED_COST_PERIOD_LOCKED",
    "SI_PREPAID_COST_PERIOD_PAST",
    "SI_BOOK_CONFLICT",
    "SI_BOOK_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/supplier-invoices/:id/book", path_params={"id": "supplier_invoice_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_book_supplier_invoice",
    title="Book Supplier Invoice",
    description="Stage the deferred Bokför step for a registered supplier invoice that has no verifikat yet (defer_invoice_booking companies). The preview shows the exact registration lines. Refused for paid invoices, credit notes, kontantmetoden and locked periods.",
    keywords=(
      "bokför leverantörsfaktura",
      "registrera men bokför inte",
      "obokförd leverantörsfaktura",
      "leverantörsskuld",
    ),
    stage=OperationStage(pending_type="book_supplier_invoice", title=lambda _input, preview=None: book_supplier_invoice_title(preview)),
  ),
  run=_book_supplier,
)


INVOICE_BOOKING_OPERATIONS: tuple[Operation, ...] = (INVOICES_BOOK, INVOICES_BULK_BOOK, SUPPLIER_INVOICES_BOOK)
