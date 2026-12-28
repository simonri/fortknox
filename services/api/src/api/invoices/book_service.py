# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/book-service.ts and book-invoice-deferred.ts (ported early by invoicing.api.01): the deferred
"Bokför" step for customer invoices (#967), one implementation behind POST /invoices/{id}/book, POST
/invoices/bulk-book and (later) the v1 operations and MCP tools.

Rules for one invoice, in order: it exists in the company, is a real invoice (not a quote, proforma, delivery note
or credit note) and is not booked; status sent or overdue; faktureringsmetoden; the invoice date is not locked
(PERIOD_LOCKED before anything is generated); an open fiscal year covers it. A dry run writes nothing.

The entry is written by api.bookkeeping (create_invoice_journal_entry -> engine); the claim on the invoice row is a
CAS update, and a lost race cancels the orphaned verifikat with a documented gap (cancel_orphaned_payment_entry).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_from_invoices import ACCRUAL_RELEASE_FAILED_WARNING, create_schedules_for_customer_invoice
from api.bookkeeping.booking_mode import books_invoices_on_issue
from api.bookkeeping.cancel_orphaned_entry import cancel_orphaned_payment_entry
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.delivered_invoice_document import delivered_invoice_document
from api.bookkeeping.document_service import link_to_journal_entry
from api.bookkeeping.entry_preview import to_entry_preview
from api.bookkeeping.invoice_entries import build_invoice_journal_entry_input, create_invoice_journal_entry
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import is_bookkeeping_error, link_basis_columns
from api.common.error_messages import get_error_message
from api.common.port_stub import PortStub
from api.common.structured_errors import get_error_entry
from api.companies.entity_type import resolve_company_entity_type
from api.invoices.issue_and_book import issuable, issue_and_book_invoice
from api.invoices.rows import CUSTOMER_JSON, ITEMS_JSON, select_one
from api.money import round_ore, to_double
from api.public_v1 import service as public_v1

INVOICE_BOOKABLE_STATUSES = ("sent", "overdue")
"""Where the revenue entry can still be created afterwards. A paid or partially paid invoice without a verifikat was
settled by a payment that booked the whole sale (kontantmetoden, before a switch of method), which this step would
double-post, or only the 1510 clearing, which needs a rättelse. Every settlement door books the sale first (sale_first)."""
BULK_BOOK_MAX_INVOICES = 200

_WARNING_EN = {
  "PDF_LINK_FAILED": "The invoice was booked, but the archived PDF could not be linked to the voucher.",
  "ACCRUAL_SCHEDULE_FAILED": "The invoice was booked, but one or more accrual schedules (periodiseringar) could not be created. "
  + "Check Bokföring > Periodiseringar.",
}
_PDF_LINK_FAILED_SV = "Fakturan bokfördes, men den arkiverade PDF-filen kunde inte kopplas till verifikationen."


@dataclass(slots=True)
class Outcome:
  """OperationOutcome: ok with `data` (or a dry-run `preview`) and `warnings`, or a failure with a registry `code`
  (and `details`) or a thrown domain `error`."""

  ok: bool
  data: Any = None
  dry_run: bool = False
  preview: Any = None
  warnings: list[dict[str, str]] = field(default_factory=list)
  code: str | None = None
  details: Any = None
  error: BaseException | None = None
  message_sv: str | None = None


@dataclass(slots=True)
class DeferredResult:
  """BookInvoiceDeferredResult: ok with the linked row, or kind 'domain' (a typed bookkeeping error) / 'code'."""

  ok: bool
  invoice: dict[str, Any] | None = None
  journal_entry_id: str | None = None
  warnings: list[dict[str, str]] = field(default_factory=list)
  kind: str | None = None
  error: BaseException | None = None
  error_code: str | None = None
  details: dict[str, Any] | None = None


def _warning_en(code: str) -> str | None:
  """The English twin; the release warning's own text is read when it occurs."""
  if code == "ACCRUAL_RELEASE_FAILED":
    return ACCRUAL_RELEASE_FAILED_WARNING["message_en"]
  return _WARNING_EN.get(code)


def to_operation_warnings(warnings: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
  return [{"code": w["code"], "message_sv": w["message"], "message_en": _warning_en(w["code"]) or w["message"]} for w in warnings]


def _customer_name(invoice: Mapping[str, Any]) -> str | None:
  customer = invoice.get("customer")
  return customer.get("name") if isinstance(customer, Mapping) else None


def _is_real_invoice(invoice: Mapping[str, Any]) -> bool:
  return not invoice.get("document_type") or invoice.get("document_type") == "invoice"


async def book_invoice_deferred(
  session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, invoice: dict[str, Any], entity_type: str, log: Any
) -> DeferredResult:
  """Write the revenue verifikat of a sent, unbooked invoice and claim it (CAS on journal_entry_id IS NULL, status,
  credited_invoice_id IS NULL). The delivered PDF is linked to the verifikat; accrual schedules follow."""
  invoice_id = str(invoice["id"])
  try:
    async with session.begin_nested():
      journal_entry = await create_invoice_journal_entry(
        session,
        company_id,
        user_id,
        invoice,
        entity_type,
        _customer_name(invoice),
        # The posting port's event, while POSTING_EVENTS is on: a person booked the invoice with the Bokför step.
        {"posting": lambda: {"link_basis": link_basis_columns("user_created")}},
      )
  except PortStub:
    raise
  except Exception as err:
    if is_bookkeeping_error(err):
      return DeferredResult(ok=False, kind="domain", error=err)
    log.error("deferred invoice booking failed", error=repr(err), invoiceId=invoice_id)
    return DeferredResult(ok=False, kind="code", error_code="INVOICE_BOOK_FAILED")

  if not journal_entry:
    return DeferredResult(ok=False, kind="code", error_code="INVOICE_BOOK_NO_FISCAL_PERIOD", details={"invoiceDate": invoice.get("invoice_date")})
  entry_id = str(journal_entry["id"])

  linked: dict[str, Any] | None = None
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("""
              UPDATE invoices SET journal_entry_id = CAST(:j AS uuid)
              WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL
                AND status IN ('sent', 'overdue') AND credited_invoice_id IS NULL
              RETURNING *
            """),
            {"j": entry_id, "i": invoice_id, "c": str(company_id)},
          )
        )
        .mappings()
        .first()
      )
      linked = pg_row(row) if row is not None else None
  except DBAPIError:
    linked = None
  if linked is None:
    await cancel_orphaned_payment_entry(
      session, company_id, user_id, entry_id, "Bokföring av kundfaktura avbröts: fakturan bokfördes samtidigt av en annan begäran."
    )
    return DeferredResult(ok=False, kind="code", error_code="INVOICE_BOOK_CONFLICT")

  warnings: list[dict[str, str]] = []
  try:
    async with session.begin_nested():
      delivered = await delivered_invoice_document(session, company_id, invoice_id, user_id)
    document_id, delivery_error, session_error = delivered.document_id, delivered.error, delivered.session_error
  except DBAPIError as err:
    document_id, delivery_error, session_error = None, err, None
  if delivery_error is not None:
    # The last reader's refusal; when the service reader was asked, the session's rides along.
    refused = {"sessionReadCode": session_error.code, "sessionReadError": str(session_error)} if session_error is not None else {}
    log.error("failed to find delivered invoice PDF for deferred booking", error=repr(delivery_error), invoiceId=invoice_id, **refused)
    warnings.append({"code": "PDF_LINK_FAILED", "message": _PDF_LINK_FAILED_SV})
  else:
    if document_id is not None:
      try:
        await link_to_journal_entry(session, company_id, document_id, entry_id, link_basis_columns("system_derived"))
      except PortStub:
        raise
      except Exception as err:
        log.error("failed to link delivered invoice PDF on deferred booking", error=repr(err), invoiceId=invoice_id, documentId=str(document_id))
        warnings.append({"code": "PDF_LINK_FAILED", "message": _PDF_LINK_FAILED_SV})

  try:
    accrual = await create_schedules_for_customer_invoice(session, company_id, user_id, invoice, list(invoice.get("items") or []), entry_id, entity_type)
    if accrual.failed > 0:
      warnings.append(
        {
          "code": "ACCRUAL_SCHEDULE_FAILED",
          "message": "Fakturan bokfördes, men en eller flera periodiseringar kunde inte skapas. Kontrollera under Bokföring → Periodiseringar.",
        }
      )
    if accrual.releases_failed > 0:
      warnings.append({"code": ACCRUAL_RELEASE_FAILED_WARNING["code"], "message": ACCRUAL_RELEASE_FAILED_WARNING["message_sv"]})
  except PortStub:
    raise
  except Exception as err:
    log.error("accrual schedule creation failed on deferred booking", error=repr(err), invoiceId=invoice_id)
    warnings.append(
      {
        "code": "ACCRUAL_SCHEDULE_FAILED",
        "message": "Fakturan bokfördes, men periodiseringarna kunde inte skapas. Kontrollera under Bokföring → Periodiseringar.",
      }
    )

  return DeferredResult(ok=True, invoice=linked, journal_entry_id=entry_id, warnings=warnings)


async def _lock_failure(session: AsyncSession, company_id: UUID | str, invoice_date: str) -> Outcome | None:
  verdict = await public_v1.check_period_lock(session, company_id, invoice_date)
  if not verdict.get("locked"):
    return None
  details: dict[str, Any] = {"reason": verdict.get("reason")}
  if verdict.get("fiscal_period_id"):
    details["fiscal_period_id"] = verdict["fiscal_period_id"]
  details["invoice_date"] = invoice_date
  return Outcome(ok=False, code="PERIOD_LOCKED", details=details)


async def _preview_invoice_entry(session: AsyncSession, company_id: UUID | str, invoice: Mapping[str, Any], entity_type: str, log: Any) -> Outcome:
  try:
    input_ = await build_invoice_journal_entry_input(session, company_id, invoice, entity_type, _customer_name(invoice))
    if not input_:
      return Outcome(ok=False, code="INVOICE_BOOK_NO_FISCAL_PERIOD", details={"invoiceDate": invoice.get("invoice_date")})
    return Outcome(ok=True, data=to_entry_preview(input_))
  except PortStub:
    raise
  except Exception as err:
    if is_bookkeeping_error(err):
      return Outcome(ok=False, code="INVOICE_BOOK_FAILED", error=err)
    log.error("deferred booking preview failed", error=repr(err), invoiceId=str(invoice.get("id")))
    return Outcome(ok=False, code="INVOICE_BOOK_FAILED")


async def book_invoice(session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, log: Any, invoice_id: str, dry_run: bool = False) -> Outcome:
  invoice = (
    await select_one(
      session,
      "SELECT i.*, (SELECT jsonb_build_object('name', cu.name) FROM customers cu WHERE cu.id = i.customer_id) AS customer, "
      + f"{ITEMS_JSON} AS items FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)",
      {"id": invoice_id, "c": str(company_id)},
    )
    if _is_uuid(invoice_id)
    else None
  )
  if invoice is None:
    return Outcome(ok=False, code="INVOICE_NOT_FOUND")
  if invoice.get("journal_entry_id"):
    return Outcome(ok=False, code="INVOICE_BOOK_ALREADY_BOOKED")
  if not _is_real_invoice(invoice) or is_credit_note_document(invoice):
    return Outcome(ok=False, code="INVOICE_BOOK_NOT_BOOKABLE")
  if invoice.get("status") not in INVOICE_BOOKABLE_STATUSES:
    return Outcome(ok=False, code="INVOICE_BOOK_INVALID_STATUS", details={"currentStatus": invoice.get("status")})

  try:
    async with session.begin_nested():
      settings = await select_one(
        session, "SELECT accounting_method, entity_type FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)}
      )
  except DBAPIError as e:
    log.error("failed to load company settings for deferred booking", error=str(e.orig), invoiceId=invoice_id)
    return Outcome(ok=False, code="INVOICE_BOOK_FAILED")
  if settings is None:
    log.error("failed to load company settings for deferred booking", invoiceId=invoice_id)
    return Outcome(ok=False, code="INVOICE_BOOK_FAILED")
  if (settings.get("accounting_method") or "accrual") != "accrual":
    return Outcome(ok=False, code="INVOICE_BOOK_CASH_METHOD")
  entity_type = await resolve_company_entity_type(session, company_id, settings.get("entity_type"))

  locked = await _lock_failure(session, company_id, invoice["invoice_date"])
  if locked:
    return locked

  if dry_run:
    preview = await _preview_invoice_entry(session, company_id, invoice, entity_type, log)
    if not preview.ok:
      return preview
    return Outcome(
      ok=True,
      dry_run=True,
      preview={
        "invoice_id": invoice["id"],
        "invoice_number": invoice.get("invoice_number"),
        "status": invoice.get("status"),
        "journal_entry": preview.data,
      },
    )

  result = await book_invoice_deferred(session, company_id=company_id, user_id=user_id, invoice=invoice, entity_type=entity_type, log=log)
  if not result.ok:
    if result.kind == "domain":
      return Outcome(ok=False, code="INVOICE_BOOK_FAILED", error=result.error)
    return Outcome(ok=False, code=result.error_code, details=result.details)
  return Outcome(ok=True, data={"invoice": result.invoice, "journal_entry_id": result.journal_entry_id}, warnings=to_operation_warnings(result.warnings))


def _is_uuid(value: str) -> bool:
  from api.common.invariants.uuid import is_uuid

  return is_uuid(value)


def _fail_item(item_id: str, error_code: str) -> dict[str, Any]:
  entry = get_error_entry(error_code)
  return {"id": item_id, "status": "failed", "error_code": error_code, "error": entry.message_sv if entry else "Något gick fel. Försök igen."}


def _fail_item_from(item_id: str, failure: Outcome) -> dict[str, Any]:
  if failure.error is not None:
    code = getattr(failure.error, "code", None)
    item: dict[str, Any] = {"id": item_id, "status": "failed"}
    if isinstance(code, str) and code:
      item["error_code"] = code
    message = get_error_message(failure.error)
    if isinstance(message, str):
      item["error"] = message
    return item
  return _fail_item(item_id, failure.code or "INTERNAL_ERROR")


async def bulk_book_invoices(
  session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, log: Any, ids: Sequence[str], dry_run: bool = False
) -> Outcome:
  """One Bokför for many invoices: drafts are issued and booked (book-at-issue companies only), sent/overdue unbooked
  invoices get the deferred step, every item reports its own outcome. Partial success: a failed item never stops the
  batch. Sequential, so voucher numbers stay gap-free and in order."""
  try:
    async with session.begin_nested():
      settings = await select_one(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  except DBAPIError:
    settings = None
  if settings is None:
    return Outcome(ok=False, code="INVOICE_SEND_COMPANY_SETTINGS_MISSING")
  if (settings.get("accounting_method") or "accrual") != "accrual":
    return Outcome(ok=False, code="INVOICE_BOOK_CASH_METHOD")
  entity_type = await resolve_company_entity_type(session, company_id, settings.get("entity_type"))

  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text(
              f"SELECT i.*, {CUSTOMER_JSON} AS customer, {ITEMS_JSON} AS items FROM invoices i "
              + "WHERE i.id = ANY(CAST(:ids AS uuid[])) AND i.company_id = CAST(:c AS uuid)"
            ),
            {"ids": [str(i) for i in ids], "c": str(company_id)},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    log.error("failed to fetch invoices for bulk book", error=str(e.orig))
    return Outcome(ok=False, code="INTERNAL_ERROR")
  invoices_by_id = {str(row["id"]): pg_row(row) for row in rows}

  lock_by_date: dict[str, Outcome | None] = {}

  async def lock_for(date: str) -> Outcome | None:
    if date not in lock_by_date:
      lock_by_date[date] = await _lock_failure(session, company_id, date)
    return lock_by_date[date]

  results: list[dict[str, Any]] = []
  previews: list[dict[str, Any]] = []
  out = previews if dry_run else results

  for item_id in dict.fromkeys(str(i) for i in ids):
    invoice = invoices_by_id.get(item_id)
    if invoice is None:
      out.append(_fail_item(item_id, "INVOICE_NOT_FOUND"))
      continue
    if not _is_real_invoice(invoice) or is_credit_note_document(invoice):
      out.append(_fail_item(item_id, "INVOICE_BOOK_NOT_BOOKABLE"))
      continue
    if invoice.get("status") == "draft":
      if not books_invoices_on_issue(settings):
        out.append(_fail_item(item_id, "INVOICE_BOOK_DEFERRED_DRAFT"))
        continue
      action = "issue_and_book"
    elif invoice.get("status") in INVOICE_BOOKABLE_STATUSES:
      if invoice.get("journal_entry_id"):
        out.append(_fail_item(item_id, "INVOICE_BOOK_ALREADY_BOOKED"))
        continue
      action = "book"
    else:
      out.append(_fail_item(item_id, "INVOICE_BOOK_INVALID_STATUS"))
      continue

    locked = await lock_for(invoice["invoice_date"])
    if locked:
      out.append(_fail_item_from(item_id, locked))
      continue

    if dry_run:
      refused = issuable(invoice, settings) if action == "issue_and_book" else None
      if refused:
        previews.append(_fail_item(item_id, refused.code))
        continue
      preview = await _preview_invoice_entry(session, company_id, invoice, entity_type, log)
      if not preview.ok:
        previews.append(_fail_item_from(item_id, preview))
        continue
      previews.append({"id": item_id, "status": "would_book", "action": action, "journal_entry": preview.data})
      continue

    if action == "issue_and_book":
      issued = await issue_and_book_invoice(session, company_id=company_id, user_id=user_id, invoice=invoice, settings=settings, log=log)
      results.append(
        {"id": item_id, "status": "booked", "journal_entry_id": issued.journal_entry_id}
        if issued.ok
        else _fail_item(item_id, issued.error_code or "INTERNAL_ERROR")
      )
      continue

    booked = await book_invoice_deferred(session, company_id=company_id, user_id=user_id, invoice=invoice, entity_type=entity_type, log=log)
    if booked.ok:
      results.append({"id": item_id, "status": "booked", "journal_entry_id": booked.journal_entry_id})
    elif booked.kind == "domain":
      results.append(_fail_item_from(item_id, Outcome(ok=False, code="INVOICE_BOOK_FAILED", error=booked.error)))
    else:
      results.append(_fail_item(item_id, booked.error_code or "INTERNAL_ERROR"))

  if dry_run:
    would_book = sum(1 for p in previews if p["status"] == "would_book")
    total_debit = 0.0
    for p in previews:
      total_debit += to_double((p.get("journal_entry") or {}).get("total_debit") or 0)
    return Outcome(
      ok=True,
      dry_run=True,
      preview={
        "results": previews,
        "summary": {"total": len(previews), "would_book": would_book, "failed": len(previews) - would_book},
        "total_debit": round_ore(total_debit),
        "note": "Drafts (action issue_and_book) get their F-number at commit, so their preview lines carry a draft tag in place of the "
        + "number. Items are booked one by one: a failed item does not stop the others.",
      },
    )

  booked_count = sum(1 for r in results if r["status"] == "booked")
  return Outcome(ok=True, data={"results": results, "summary": {"total": len(results), "booked": booked_count, "failed": len(results) - booked_count}})
