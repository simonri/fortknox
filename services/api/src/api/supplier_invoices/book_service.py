"""The deferred "Bokför" step for supplier invoices (#967): port of src/lib/supplier-invoices/book-service.ts (ported
early by purchasing.api.01 for POST /supplier-invoices/{id}/book).

Rules, in order: the invoice exists in the company, is not a credit note and is not booked yet; status registered,
approved or overdue; no registration verifikat of it still stands (else it is linked back, not booked twice);
faktureringsmetoden; the registration date is not locked (PERIOD_LOCKED); an open fiscal year covers
it. A dry run previews the lines the generator would post and writes nothing.
"""

from typing import Any

from api.accounts.ops import attempt, db_message
from api.bookkeeping import accruals_from_invoices, cancel_orphaned_entry, supplier_invoice_underlag
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.booking_mode import supplier_invoice_registration_date
from api.bookkeeping.entry_preview import to_entry_preview
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import is_bookkeeping_error
from api.public_v1 import service as public_v1
from api.supplier_invoices.rows import update_rows
from api.supplier_invoices.standing_registration import find_standing_registration

# Statuses where the registration entry can still be created afterwards (paid ones were booked by their payment).
SUPPLIER_INVOICE_BOOKABLE_STATUSES = ("registered", "approved", "overdue")

_ACCRUAL_PARTIAL = {
  "code": "ACCRUAL_SCHEDULE_FAILED",
  "message_sv": "Fakturan bokfördes, men en eller flera periodiseringar kunde inte skapas. Kontrollera under Bokföring → Periodiseringar.",
  "message_en": ("The invoice was booked, but one or more accrual schedules (periodiseringar) could not be created. Check Bokföring > Periodiseringar."),
}
_ACCRUAL_FAILED = {
  "code": "ACCRUAL_SCHEDULE_FAILED",
  "message_sv": "Fakturan bokfördes, men periodiseringarna kunde inte skapas. Kontrollera under Bokföring → Periodiseringar.",
  "message_en": "The invoice was booked, but its accrual schedules (periodiseringar) could not be created. Check Bokföring > Periodiseringar.",
}

# The invoice with its items and supplier (id, name, supplier_type), each scoped to the invoice's company.
SELECT_WITH_JOINS = """
  SELECT si.*,
         COALESCE((SELECT json_agg(i) FROM supplier_invoice_items i WHERE i.supplier_invoice_id = si.id), '[]'::json) AS items,
         (SELECT json_build_object('id', s.id, 'name', s.name, 'supplier_type', s.supplier_type)
            FROM suppliers s WHERE s.id = si.supplier_id AND s.company_id = si.company_id) AS supplier
    FROM supplier_invoices si WHERE si.id = CAST(CAST(:id AS text) AS uuid) AND si.company_id = CAST(:c AS uuid)
"""


def _has_accrual(items: list[dict[str, Any]]) -> bool:
  return any(item.get("accrual_period_start") and item.get("accrual_period_end") for item in items)


async def book_supplier_invoice(ctx: OperationContext, supplier_invoice_id: str, *, dry_run: bool = False) -> OperationOutcome:
  company = str(ctx.company_id)
  found = await attempt(ctx.session, SELECT_WITH_JOINS, {"id": supplier_invoice_id, "c": company})
  invoice = pg_row(found.first) if found.first is not None else None
  if invoice is None:
    return OperationOutcome(ok=False, code="SI_NOT_FOUND")
  if invoice.get("registration_journal_entry_id"):
    return OperationOutcome(ok=False, code="SI_BOOK_ALREADY_BOOKED")
  if invoice.get("is_credit_note"):
    return OperationOutcome(ok=False, code="SI_BOOK_NOT_BOOKABLE")
  if invoice["status"] not in SUPPLIER_INVOICE_BOOKABLE_STATUSES:
    return OperationOutcome(ok=False, code="SI_BOOK_INVALID_STATUS", details={"currentStatus": invoice["status"]})

  # A registration booked from this invoice can stand while the invoice names none: the invoice takes that verifikat back
  # instead of being booked a second time. A failed read aborts.
  try:
    async with ctx.session.begin_nested():
      standing = await find_standing_registration(ctx.session, company, supplier_invoice_id)
  except Exception as err:
    ctx.log.error("failed to look for a standing registration before booking", error=str(err), invoiceId=supplier_invoice_id)  # noqa: TRY400 -- the TS logged the error object
    return OperationOutcome(ok=False, code="SI_BOOK_FAILED")
  if standing is not None:
    if not dry_run:
      relinked = await update_rows(
        ctx.session,
        "supplier_invoices",
        {"registration_journal_entry_id": standing},
        "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND registration_journal_entry_id IS NULL",
        {"id": supplier_invoice_id, "c": company},
      )
      if relinked.error is not None:
        ctx.log.error(
          "failed to hand the invoice back to its standing registration",
          error=db_message(relinked.error),
          invoiceId=supplier_invoice_id,
          journalEntryId=standing,
        )
        return OperationOutcome(ok=False, code="SI_BOOK_FAILED")
    return OperationOutcome(ok=False, code="SI_BOOK_ALREADY_BOOKED")

  # Fail closed: booking with guessed settings could apply the wrong method's rules.
  settings_result = await attempt(ctx.session, "SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company})
  if settings_result.error is not None or settings_result.first is None:
    ctx.log.error(
      "failed to load company settings for deferred booking",
      error=db_message(settings_result.error) if settings_result.error is not None else None,
      invoiceId=supplier_invoice_id,
    )
    return OperationOutcome(ok=False, code="SI_BOOK_FAILED")
  if (settings_result.first.get("accounting_method") or "accrual") != "accrual":
    return OperationOutcome(ok=False, code="SI_BOOK_CASH_METHOD")

  items: list[dict[str, Any]] = invoice.get("items") or []
  supplier = invoice.get("supplier") or {}
  supplier_type = supplier.get("supplier_type") or "company"
  # The date the registration builder dates the verifikat on: the invoice date, or for an EU goods acquisition at the
  # latest the 15th of the month after its delivery (ML 7 kap. 26 §).
  registration_date = supplier_invoice_registration_date(invoice, supplier_type)
  verdict = await public_v1.check_period_lock(ctx.session, ctx.company_id, registration_date)
  if verdict.get("locked"):
    details: dict[str, Any] = {"reason": verdict.get("reason")}
    if verdict.get("fiscal_period_id"):
      details["fiscal_period_id"] = verdict["fiscal_period_id"]
    details["invoice_date"] = invoice["invoice_date"]
    if registration_date != invoice["invoice_date"]:
      details["entry_date"] = registration_date
    return OperationOutcome(ok=False, code="PERIOD_LOCKED", details=details)

  supplier_name = supplier.get("name")
  no_period = OperationOutcome(ok=False, code="SI_BOOK_NO_FISCAL_PERIOD", details={"invoiceDate": invoice["invoice_date"]})

  def generator_failure(err: BaseException) -> OperationOutcome:
    if is_bookkeeping_error(err):
      return OperationOutcome(ok=False, code="SI_BOOK_FAILED", error=err)
    ctx.log.error("deferred registration booking failed", error=str(err), invoiceId=supplier_invoice_id)
    return OperationOutcome(ok=False, code="SI_BOOK_FAILED")

  if dry_run:
    try:
      entry_input = await entries.build_supplier_invoice_registration_entry_input(ctx.session, company, invoice, items, supplier_type, supplier_name)
    except Exception as err:
      return generator_failure(err)
    if entry_input is None:
      return no_period
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "supplier_invoice_id": invoice["id"],
        "arrival_number": invoice.get("arrival_number"),
        "supplier_invoice_number": invoice.get("supplier_invoice_number"),
        "supplier_name": supplier_name,
        "total": invoice["total"],
        "currency": invoice["currency"],
        "status": invoice["status"],
        "journal_entry": to_entry_preview(entry_input),
        "creates_accrual_schedules": _has_accrual(items),
      },
    )

  try:
    journal_entry = await entries.create_supplier_invoice_registration_entry(
      ctx.session, company, ctx.user_id, invoice, items, supplier_type, supplier_name, lambda: {"link_basis": link_basis_columns("user_created")}
    )
  except Exception as err:
    return generator_failure(err)
  # None ONLY when no fiscal period covers invoice_date; nothing was posted.
  if journal_entry is None:
    return no_period
  entry_id = str(journal_entry["id"])

  # CAS-guarded link: only claim the invoice if it is still unbooked and still bookable.
  linked = await update_rows(
    ctx.session,
    "supplier_invoices",
    {"registration_journal_entry_id": entry_id},
    "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND registration_journal_entry_id IS NULL AND status = ANY(:statuses)",
    {"id": supplier_invoice_id, "c": company, "statuses": list(SUPPLIER_INVOICE_BOOKABLE_STATUSES)},
  )
  if linked.error is not None or len(linked.rows) != 1:
    await cancel_orphaned_entry.cancel_orphaned_payment_entry(
      ctx.session,
      company,
      ctx.user_id,
      entry_id,
      "Bokföring av leverantörsfaktura avbröts: fakturan bokfördes samtidigt av en annan begäran.",
    )
    return OperationOutcome(ok=False, code="SI_BOOK_CONFLICT")

  # Anchor the invoice's floating retained document to the fresh registration verifikat (never raises).
  await supplier_invoice_underlag.anchor_supplier_invoice_document(ctx.session, company, supplier_invoice_id)

  warnings: list[dict[str, str]] = []
  if _has_accrual(items):
    try:
      schedule_result = await accruals_from_invoices.create_schedules_for_supplier_invoice(ctx.session, company, ctx.user_id, invoice, items, entry_id)
      if schedule_result.failed > 0:
        warnings.append(_ACCRUAL_PARTIAL)
      if schedule_result.releases_failed > 0:
        warnings.append(dict(accruals_from_invoices.ACCRUAL_RELEASE_FAILED_WARNING))
    except Exception as err:
      ctx.log.error("accrual schedule creation failed on deferred booking", error=str(err), invoiceId=supplier_invoice_id)  # noqa: TRY400 -- the TS logged the error object
      warnings.append(_ACCRUAL_FAILED)

  return OperationOutcome(ok=True, data={"supplier_invoice": pg_row(linked.rows[0]), "journal_entry_id": entry_id}, warnings=warnings)
