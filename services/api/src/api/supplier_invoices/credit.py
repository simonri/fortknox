"""Credit a registered supplier invoice with a kreditfaktura ("Kreditera"): port of src/lib/supplier-invoices/credit.ts
(ported early by purchasing.api.01 for POST /supplier-invoices/{id}/credit), with the three credit-target.ts helpers it
reads (credit_amount, compare_credit_to_invoice, credit_note_from_reading).

What a credit does: a credit note row mirrors the WHOLE original and rests at 'credited'; the reversing verifikat
(Dr 2440, Cr cost and 2641) is posted on the credit note's date whenever the original reached the ledger, and a
deferring company's original without a verifikat is booked first by the Bokför step, on its own date (accounted#58); an
original whose rows do not add up to its payable is refused before anything is written; the original
moves to 'credited' with nothing left to pay; periodisering schedules on the original stop (best effort). From the
inbox, the item's reading gives the date, number and document, the credit must be for the whole invoice, and the item
is marked converted, its staged conversions rejected as superseded.

At f55bc8614 (purchasing.delta.10, purchasing.delta.11).
"""

import datetime as dt
import math
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Annotated, Any

from pydantic import ConfigDict

from api.accounts.ops import attempt, db_message, sqlstate
from api.agent import service as agent
from api.bookkeeping import accruals_service, booking_mode, posting_port
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import is_bookkeeping_error
from api.bookkeeping.supplier_invoice_business_events import supplier_invoice_storno_business_event
from api.common.api_schemas._shared import IsoDate, Uuid
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.structured_errors import get_error_entry
from api.common.zod import OMIT, ZodModel, ZString, max_len, min_len, trim
from api.companies.accounting_method import SettingsRead, check_accounting_method
from api.currency.currency_utils import sek_of_foreign
from api.events.bus import event_bus
from api.events.types import SupplierInvoiceCredited, event
from api.money import round_ore, to_double
from api.public_v1 import service as public_v1
from api.supplier_invoices import book_service
from api.supplier_invoices import service as purchasing
from api.supplier_invoices.credit_note import SUPPLIER_CREDIT_NOTE_STATUS, build_supplier_credit_note_row, supplier_credit_note_number
from api.supplier_invoices.rows import insert_rows, update_rows
from api.supplier_invoices.self_billing import archive as self_billing_archive
from api.supplier_invoices.self_billing.snapshot import credit_note_self_billing_snapshot
from api.transactions.payments import order_signed_payment
from api.vat import service as vat

_ACCRUAL_CANCEL_PARTIAL_SV = " ".join(
  (
    "Fakturan krediterades, men en eller flera periodiseringsverifikat kunde inte vändas.",
    "Periodiseringen är fortfarande aktiv: kontrollera under Bokföring → Periodiseringar.",
  )
)


class CreditSupplierInvoiceInputSchema(ZodModel):
  """The optional request body every door accepts (a strict object)."""

  model_config = ConfigDict(extra="forbid")

  credit_date: IsoDate = OMIT
  supplier_credit_note_number: Annotated[ZString, trim(), min_len(1), max_len(100)] = OMIT
  document_id: Uuid = OMIT
  inbox_item_id: Uuid = OMIT


# ── credit-target.ts helpers ────────────────────────────────────────────────────────────────────────────────────────


def _finite_number(value: Any) -> float | None:
  if isinstance(value, bool) or not isinstance(value, int | float):
    return None
  return float(value) if math.isfinite(value) else None


def credit_amount(total: Any) -> float | None:
  """The credit note's amount as a positive figure; None when not read (or zero)."""
  n = _finite_number(total)
  if n is None or n == 0:
    return None
  return to_double(round_ore(abs(n)))


def compare_credit_to_invoice(credit: Mapping[str, Any], invoice: Mapping[str, Any]) -> str:
  """'full' | 'partial' | 'amount_missing' | 'currency' | 'exceeds'."""
  amount = credit_amount(credit.get("total"))
  if amount is None:
    return "amount_missing"
  if credit.get("currency") and str(credit["currency"]).upper() != str(invoice["currency"]).upper():
    return "currency"
  invoice_total = to_double(round_ore(invoice["total"]))
  if amount == invoice_total:
    return "full"
  return "partial" if amount < invoice_total else "exceeds"


def _text(value: Any) -> str | None:
  return value.strip() if isinstance(value, str) and value.strip() != "" else None


def credit_note_from_reading(extracted: Mapping[str, Any] | None) -> dict[str, Any]:
  """What an inbox item's reading says about the credit note: total, currency, the referenced invoice number, its own
  number and date."""
  invoice = (extracted or {}).get("invoice") or {}
  totals = (extracted or {}).get("totals") or {}
  total = _finite_number(totals.get("total"))
  subtotal = _finite_number(totals.get("subtotal"))
  vat_amount = _finite_number(totals.get("vatAmount"))
  summed = to_double(round_ore(abs(subtotal) + abs(vat_amount))) if subtotal is not None and vat_amount is not None else None
  date = _text(invoice.get("invoiceDate"))
  return {
    "total": total if total is not None and total != 0 else summed,
    "currency": _text(invoice.get("currency")),
    "referencedNumber": _text(invoice.get("creditedInvoiceNumber")),
    "creditNoteNumber": _text(invoice.get("invoiceNumber")),
    "creditNoteDate": date if date and is_iso_date_shaped(date) else None,
  }


# ── credit.ts ───────────────────────────────────────────────────────────────────────────────────────────────────────

# Everything the credit reads off the original, with its supplier and items (each scoped to the company).
_ORIGINAL = """
  SELECT si.id, si.supplier_id, si.supplier_invoice_number, si.invoice_date, si.status,
         si.currency, si.exchange_rate,
         si.subtotal, si.subtotal_sek, si.vat_amount, si.vat_amount_sek, si.total, si.total_sek,
         si.vat_treatment, si.reverse_charge, si.reverse_charge_kind, si.remaining_amount,
         si.registration_journal_entry_id, si.payment_journal_entry_id, si.paid_at, si.paid_amount,
         si.is_credit_note, si.credited_invoice_id, si.arrival_number, si.default_dimensions,
         si.is_self_billed, si.self_billing_agreement_ref, si.self_billing_snapshot,
         (SELECT json_build_object('id', s.id, 'name', s.name, 'supplier_type', s.supplier_type)
            FROM suppliers s WHERE s.id = si.supplier_id AND s.company_id = si.company_id) AS supplier,
         COALESCE((SELECT json_agg(i) FROM supplier_invoice_items i WHERE i.supplier_invoice_id = si.id), '[]'::json) AS items
    FROM supplier_invoices si WHERE si.id = CAST(CAST(:id AS text) AS uuid) AND si.company_id = CAST(:c AS uuid)
"""


def _original_payable_sek(original: Mapping[str, Any]) -> Any:
  """What the original owes in SEK, the figure its registration put on 244x: the stored SEK total, else the total of a
  SEK invoice, else the total at its rate. None for a foreign invoice with neither."""
  if original.get("total_sek") is not None:
    return original["total_sek"]
  if original.get("total") is None or original["currency"] == "SEK":
    return original.get("total")
  rate = original.get("exchange_rate")
  return sek_of_foreign(original["total"], rate) if rate is not None and rate > 0 else None


def _rows_mismatch(err: entries.SupplierCreditNoteRowsMismatchError) -> OperationOutcome:
  """The refusal of rows that do not add up to the invoice, with both figures."""
  details = {"rows_payable_sek": err.rows_payable_sek, "invoice_payable_sek": err.invoice_payable_sek}
  return OperationOutcome(ok=False, code="SI_CREDIT_ROWS_MISMATCH", details=details)


def _original_booking_refusal(original_id: str, failure: OperationOutcome) -> OperationOutcome:
  """The credit refusal for an original the Bokför step would not book (accounted#58): a lock on the original's date gets
  its own code, every other refusal carries the Bokför step's own code in details.original_booking_code."""
  if failure.code == "PERIOD_LOCKED":
    return OperationOutcome(ok=False, code="SI_CREDIT_ORIGINAL_PERIOD_LOCKED", details={"original_id": original_id, **(failure.details or {})})
  error_code = getattr(failure.error, "code", None)
  code = "SI_CREDIT_ORIGINAL_BOOK_FAILED"
  message_sv: str | None = None
  if failure.error is not None:
    # A typed bookkeeping error names the concrete cause; the registered message names the next step.
    entry = get_error_entry(code)
    message_sv = f"{entry.message_sv if entry else code} {get_error_message(failure.error, context='supplier_invoice')}"
  return OperationOutcome(
    ok=False,
    code=code,
    details={
      "original_id": original_id,
      "original_booking_code": error_code if isinstance(error_code, str) else failure.code,
      **(failure.details or {}),
    },
    message_sv=message_sv,
  )


def _failed(error: BaseException | None) -> OperationOutcome:
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


def _now_iso() -> str:
  return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _credit_items_for(credit_note_id: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [
    {
      "supplier_invoice_id": credit_note_id,
      "sort_order": item.get("sort_order"),
      "description": item.get("description"),
      "quantity": item.get("quantity"),
      "unit": item.get("unit"),
      "unit_price": item.get("unit_price"),
      "line_total": item.get("line_total"),
      "account_number": item.get("account_number"),
      "vat_code": item.get("vat_code"),
      "vat_rate": vat.normalize_vat_rate_to_fraction(item.get("vat_rate")),
      "vat_amount": item.get("vat_amount"),
      # The self-assessed RC rate, so the credit reverses fiktiv moms at the original's rate.
      "reverse_charge_rate": item.get("reverse_charge_rate"),
      "apply_slp": item.get("apply_slp") or False,
      "dimensions": item.get("dimensions") or {},
    }
    for item in items
  ]


async def _rollback_credit_note(ctx: OperationContext, credit_note_id: str, reason: str, journal_entry_posted: bool) -> None:
  """Before a verifikat exists the row is deleted; after one may have been committed it is kept as 'reversed'."""
  company = str(ctx.company_id)
  if not journal_entry_posted:
    # Its rows go with it (ON DELETE CASCADE): a refused delete keeps them.
    deleted = await attempt(
      ctx.session, "DELETE FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": credit_note_id, "c": company}
    )
    if deleted.error is not None:
      ctx.log.error("credit note hard rollback failed: orphan row", error=db_message(deleted.error), creditNoteId=credit_note_id, reason=reason)
    return
  marked = await update_rows(
    ctx.session,
    "supplier_invoices",
    {"status": "reversed", "reversed_at": _now_iso()},
    "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": credit_note_id, "c": company},
  )
  if marked.error is not None:
    ctx.log.error(
      "credit note soft rollback failed: manual reconciliation required", error=db_message(marked.error), creditNoteId=credit_note_id, reason=reason
    )


async def _reverse_own_credit_entry(ctx: OperationContext, journal_entry_id: str, credit_date: str, credit_note_id: str) -> None:
  """Take back the credit verifikat this credit just posted, on the credit date, when the credit note cannot point at it
  or a concurrent credit won the race. While POSTING_EVENTS is on, the storno records ledger.storno of the credit note."""
  await posting_port.reverse_journal_entry(
    ctx.session,
    str(ctx.company_id),
    ctx.user_id,
    entry_id=journal_entry_id,
    reversal_date=credit_date,
    event=lambda: supplier_invoice_storno_business_event(credit_note_id, today_iso_stockholm(), link_basis_columns("system_derived")),
  )


async def credit_supplier_invoice(
  ctx: OperationContext,
  supplier_invoice_id: str,
  input_: Mapping[str, Any] | None = None,
  *,
  dry_run: bool = False,
  emit: Callable[[Any], Any] | None = None,
) -> OperationOutcome:
  input_ = input_ or {}
  company = str(ctx.company_id)

  found = await attempt(ctx.session, _ORIGINAL, {"id": supplier_invoice_id, "c": company})
  if found.error is not None:
    return _failed(found.error)
  if found.first is None:
    return OperationOutcome(ok=False, code="SI_NOT_FOUND")
  original = pg_row(found.first)

  if original.get("is_credit_note"):
    return OperationOutcome(
      ok=False,
      code="VALIDATION_ERROR",
      details={"field": "supplier_invoice_id", "message": "A credit note cannot be credited: undo the credit on the original instead."},
    )
  if original["status"] == "credited":
    return OperationOutcome(ok=False, code="SI_CREDIT_ALREADY_CREDITED")

  # A signed bank payment still executes: crediting beside it closes an invoice the bank is about to pay. The way out is
  # cancelling that payment first (crm#1243), on a dry run too.
  signed = await order_signed_payment.find_signed_bank_payment(ctx.session, company, supplier_invoice_id)
  if signed is not None:
    return OperationOutcome(ok=False, code="SI_BANK_PAYMENT_UNDER_WAY", details=order_signed_payment.signed_bank_payment_details(signed))

  supplier = original.get("supplier")
  original_items: list[dict[str, Any]] = original.get("items") or []

  # A self-billing invoice is credited by our own credit note: its number comes from the same series and Fortknox makes the
  # document, so a supplier's number, document or inbox item has no place here (crm#1367).
  self_billing: dict[str, Any] | None = None
  if original.get("is_self_billed"):
    if input_.get("supplier_credit_note_number") or input_.get("document_id") or input_.get("inbox_item_id"):
      return OperationOutcome(ok=False, code="SI_SELF_BILL_UNSUPPORTED", details={"reason": "credit_input"})
    snapshot = (
      credit_note_self_billing_snapshot(
        original.get("self_billing_snapshot"), {"number": original["supplier_invoice_number"], "invoice_date": original["invoice_date"]}
      )
      if original.get("supplier_invoice_number")
      else None
    )
    if snapshot is None or not original.get("self_billing_agreement_ref"):
      ctx.log.error("credit: the self-billing invoice has no readable snapshot", supplierInvoiceId=supplier_invoice_id)
      return OperationOutcome(ok=False, code="SI_CREDIT_FAILED", details={"step": "self_billing_snapshot"})
    self_billing = {"agreementRef": original["self_billing_agreement_ref"], "snapshot": snapshot}

  # The credit note in the inbox, when the credit comes from one.
  item: dict[str, Any] | None = None
  if input_.get("inbox_item_id"):
    item_result = await attempt(
      ctx.session,
      """SELECT id, document_id, matched_supplier_id, extracted_data, created_supplier_invoice_id, created_journal_entry_id
           FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)""",
      {"id": str(input_["inbox_item_id"]), "c": company},
    )
    if item_result.error is not None:
      return _failed(item_result.error)
    if item_result.first is None:
      return OperationOutcome(ok=False, code="INBOX_ITEM_NOT_FOUND")
    item = pg_row(item_result.first)
    if item.get("created_supplier_invoice_id") or item.get("created_journal_entry_id"):
      return OperationOutcome(
        ok=False,
        code="INBOX_ITEM_ALREADY_CONVERTED",
        details={"supplier_invoice_id": item.get("created_supplier_invoice_id"), "journal_entry_id": item.get("created_journal_entry_id")},
      )

  reading = credit_note_from_reading(item.get("extracted_data")) if item is not None else None
  if item is not None and reading is not None:
    # From this invoice's supplier and for all of it: the credit mirrors the whole original.
    if item.get("matched_supplier_id") and item["matched_supplier_id"] != original["supplier_id"]:
      return OperationOutcome(
        ok=False,
        code="SI_CREDIT_DOCUMENT_MISMATCH",
        details={"reason": "supplier", "inbox_supplier_id": item["matched_supplier_id"], "invoice_supplier_id": original["supplier_id"]},
      )
    verdict = compare_credit_to_invoice(reading, original)
    figures = {
      "credit_total": credit_amount(reading["total"]),
      "credit_currency": reading["currency"],
      "invoice_total": original["total"],
      "invoice_currency": original["currency"],
    }
    if verdict == "partial":
      return OperationOutcome(ok=False, code="SI_CREDIT_PARTIAL", details=figures)
    if verdict != "full":
      return OperationOutcome(ok=False, code="SI_CREDIT_DOCUMENT_MISMATCH", details={"reason": verdict, **figures})

  # Date: given, else the credit note's own, else today (Stockholm).
  document_date = (reading or {}).get("creditNoteDate")
  credit_date = input_.get("credit_date") or document_date or today_iso_stockholm()
  date_source = "input" if input_.get("credit_date") else ("document" if document_date else "today")
  if not is_iso_date_shaped(credit_date):
    return OperationOutcome(ok=False, code="VALIDATION_ERROR", details={"field": "credit_date", "message": "Expected YYYY-MM-DD."})
  if date_source != "today" and credit_date < original["invoice_date"]:
    return OperationOutcome(
      ok=False,
      code="VALIDATION_ERROR",
      details={
        "field": "credit_date",
        "message": f"A credit note cannot be dated before the invoice it credits ({original['invoice_date']}).",
        "credit_date": credit_date,
        "invoice_date": original["invoice_date"],
      },
    )

  supplier_number = input_.get("supplier_credit_note_number")
  if supplier_number is None:
    supplier_number = (reading or {}).get("creditNoteNumber")
  # A self-billing credit note's number is drawn from the series on insert.
  credit_number = None if self_billing is not None else supplier_credit_note_number(original["supplier_invoice_number"], supplier_number)

  # The document: given, else the inbox item's; it becomes the credit verifikat's underlag.
  document_id = input_.get("document_id") or (item or {}).get("document_id")
  document_id = str(document_id) if document_id else None
  if document_id:
    doc = await attempt(
      ctx.session,
      "SELECT id, journal_entry_id FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": document_id, "c": company},
    )
    if doc.error is not None:
      return _failed(doc.error)
    if doc.first is None:
      return OperationOutcome(ok=False, code="SI_CREDIT_DOCUMENT_UNAVAILABLE", details={"reason": "not_found", "document_id": document_id})
    linked_to = doc.first.get("journal_entry_id")
    if linked_to:
      return OperationOutcome(
        ok=False,
        code="SI_CREDIT_DOCUMENT_UNAVAILABLE",
        details={"reason": "linked", "document_id": document_id, "journal_entry_id": str(linked_to)},
      )

  # The credit is booked on its own date: that period must take a verifikat.
  lock = await public_v1.check_period_lock(ctx.session, ctx.company_id, credit_date)
  if lock.get("locked"):
    details: dict[str, Any] = {"reason": lock.get("reason"), "credit_date": credit_date, "date_source": date_source}
    if lock.get("fiscal_period_id"):
      details["fiscal_period_id"] = lock["fiscal_period_id"]
    return OperationOutcome(ok=False, code="SI_CREDIT_PERIOD_LOCKED", details=details)

  # Fail closed (accounted#58): read as faktureringsmetoden, an unpaid kontantmetod original would get a reversal of a cost
  # never booked.
  settings = await attempt(
    ctx.session, "SELECT accounting_method, defer_invoice_booking FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company}
  )
  method = check_accounting_method(SettingsRead(settings.first, settings.error))
  if not method.ok:
    return OperationOutcome(ok=False, code=method.code, details=method.details)
  # Kontantmetoden skips only while the original is still unpaid: nothing reached the ledger.
  posts_entry = booking_mode.supplier_credit_note_needs_journal_entry(method.accounting_method, original)
  # accounted#58: a deferring company's original that was never booked is booked first, on its own date.
  books_original_first = booking_mode.supplier_credit_books_original_first(settings.first, original)
  supplier_type = (supplier or {}).get("supplier_type") or "swedish_business"

  # The credit's verifikat reverses the rows: they must add up to what the invoice owes, or 2440 would be left off by
  # the difference. Asked before anything is written, the dry run included.
  payable_sek = _original_payable_sek(original)
  if posts_entry:
    try:
      await entries.assert_supplier_credit_note_rows_match_payable(ctx.session, company, original, original_items, supplier_type, payable_sek)
    except entries.SupplierCreditNoteRowsMismatchError as err:
      return _rows_mismatch(err)
    except Exception as err:
      return _failed(err)

  # The Bokför step's dry run is every check that booking the original runs and writes nothing: a refusal there refuses
  # the credit before anything is written.
  original_id = str(original["id"])
  original_entry_preview: Any = None
  if books_original_first:
    planned = await book_service.book_supplier_invoice(ctx, original_id, dry_run=True)
    if not planned.ok:
      # Booked since it was read: the credit reverses that verifikat.
      if planned.code != "SI_BOOK_ALREADY_BOOKED":
        return _original_booking_refusal(original_id, planned)
      books_original_first = False
    elif planned.dry_run:
      original_entry_preview = (planned.preview or {}).get("journal_entry")

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "credit_note": {
          "supplier_id": original["supplier_id"],
          "supplier_invoice_number": credit_number,
          "invoice_date": credit_date,
          "due_date": credit_date,
          "status": SUPPLIER_CREDIT_NOTE_STATUS,
          "currency": original["currency"],
          "exchange_rate": original.get("exchange_rate"),
          "subtotal": original.get("subtotal"),
          "vat_amount": original.get("vat_amount"),
          "total": original.get("total"),
          "is_credit_note": True,
          "credited_invoice_id": original["id"],
          "document_id": document_id,
          "is_self_billed": self_billing is not None,
          "items": [{k: v for k, v in row.items() if k != "supplier_invoice_id"} for row in _credit_items_for("(new)", original_items)],
        },
        "original_id": original["id"],
        "original_supplier_invoice_number": original["supplier_invoice_number"],
        # Names the original when it has no supplier number.
        "original_arrival_number": original.get("arrival_number"),
        "supplier_name": (supplier or {}).get("name"),
        "credit_date": credit_date,
        "date_source": date_source,
        "inbox_item_id": (item or {}).get("id"),
        "original_will_become": "credited",
        "would_create_reversal_journal_entry": posts_entry,
        # accounted#58: the original's own verifikat posts first, on its date.
        **({"would_book_original_first": True, "original_journal_entry": original_entry_preview} if books_original_first else {}),
      },
    )

  # accounted#58: the registration first, through the Bokför step, once every check above has passed. If a later step
  # fails the registration stays: the failure names it (partial_posted_ids), and a retry credits it like any booked one.
  original_journal_entry_id: str | None = None
  warnings: list[dict[str, str]] = []
  if books_original_first:
    booked = await book_service.book_supplier_invoice(ctx, original_id)
    if not booked.ok:
      # A concurrent Bokför got there first: the credit reverses that verifikat.
      if booked.code != "SI_BOOK_ALREADY_BOOKED":
        return _original_booking_refusal(original_id, booked)
    elif not booked.dry_run:
      original_journal_entry_id = str(booked.data["journal_entry_id"])
      warnings.extend(booked.warnings)
      ctx.log.info("credit: booked the deferred original first", supplierInvoiceId=supplier_invoice_id, originalJournalEntryId=original_journal_entry_id)

  def after_original(failure: OperationOutcome) -> OperationOutcome:
    if original_journal_entry_id is None:
      return failure
    posted = {"original_journal_entry_id": original_journal_entry_id}
    return replace(failure, details={**(failure.details or {}), **posted}, partial_posted_ids={**(failure.partial_posted_ids or {}), **posted})

  try:
    arrival_number: int | None = await purchasing.get_next_arrival_number(ctx.session, ctx.company_id)
    arrival_error: BaseException | None = None
  except Exception as err:
    arrival_number, arrival_error = None, err
  if arrival_error is not None or arrival_number is None:
    ctx.log.error("credit: arrival number allocation failed", error=str(arrival_error) if arrival_error else "null")
    return after_original(OperationOutcome(ok=False, code="SI_CREDIT_FAILED", details={"step": "arrival_number"}))

  inserted = await insert_rows(
    ctx.session,
    "supplier_invoices",
    build_supplier_credit_note_row(
      original,
      user_id=ctx.user_id,
      company_id=company,
      arrival_number=arrival_number,
      date=credit_date,
      supplier_credit_note_number_=credit_number,
      document_id=document_id,
      self_billing=self_billing,
    ),
  )
  if inserted.error is not None or inserted.first is None:
    ctx.log.error("credit: credit note insert failed", error=db_message(inserted.error) if inserted.error else None, supplierInvoiceId=supplier_invoice_id)
    return after_original(OperationOutcome(ok=False, code="SI_CREDIT_FAILED", details={"step": "credit_note_insert", "pg_code": sqlstate(inserted.error)}))
  credit_note = pg_row(inserted.first)
  credit_note_id = str(credit_note["id"])

  if original_items:
    items_result = await insert_rows(ctx.session, "supplier_invoice_items", _credit_items_for(credit_note_id, original_items))
    if items_result.error is not None:
      await _rollback_credit_note(ctx, credit_note_id, "items_insert", False)
      return after_original(
        OperationOutcome(ok=False, code="SI_CREDIT_FAILED", details={"step": "credit_items_insert", "pg_code": sqlstate(items_result.error)})
      )

  journal_entry_id: str | None = None
  if posts_entry:
    try:
      # The ORIGINAL items: deferred lines carry their periodisering fields there.
      entry = await entries.create_supplier_credit_note_entry(
        ctx.session,
        company,
        ctx.user_id,
        credit_note,
        original_items,
        supplier_type,
        (supplier or {}).get("name"),
        payable_sek,
        lambda: {"link_basis": link_basis_columns("user_created"), "inbox_item_id": (item or {}).get("id")},
      )
      if entry is None:
        # No fiscal year covers the date: a credit without its verifikat would leave reskontra and ledger apart.
        await _rollback_credit_note(ctx, credit_note_id, "no_fiscal_period", False)
        return after_original(
          OperationOutcome(
            ok=False, code="SI_CREDIT_FAILED", details={"step": "credit_journal_entry", "reason": "no_fiscal_period", "credit_date": credit_date}
          )
        )
      journal_entry_id = str(entry["id"])
    except entries.SupplierCreditNoteRowsMismatchError as err:
      # The backstop: raised before the engine was called, so nothing was posted.
      await _rollback_credit_note(ctx, credit_note_id, "rows_mismatch", False)
      return after_original(_rows_mismatch(err))
    except Exception as err:
      # The engine threw: assume the entry may have committed.
      await _rollback_credit_note(ctx, credit_note_id, "credit_journal_entry", True)
      if is_bookkeeping_error(err):
        return after_original(OperationOutcome(ok=False, code="SI_CREDIT_FAILED", error=err))
      ctx.log.error("credit: journal entry failed", error=str(err), supplierInvoiceId=supplier_invoice_id, creditNoteId=credit_note_id)  # noqa: TRY400 -- the TS logged the error object
      return after_original(OperationOutcome(ok=False, code="SI_CREDIT_FAILED", details={"step": "credit_journal_entry"}))

    link = await update_rows(
      ctx.session,
      "supplier_invoices",
      {"registration_journal_entry_id": journal_entry_id},
      "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": credit_note_id, "c": company},
    )
    if link.error is not None:
      # Never leave a posted reversal without its credit note row: storno it and keep the row as reversed.
      ctx.log.error(
        "credit: linking the verifikat failed, stornoing it", error=db_message(link.error), creditNoteId=credit_note_id, journalEntryId=journal_entry_id
      )
      try:
        await _reverse_own_credit_entry(ctx, journal_entry_id, credit_date, credit_note_id)
      except Exception as rev_err:
        ctx.log.error("credit: storno after link failure failed, manual reconciliation required", error=str(rev_err), journalEntryId=journal_entry_id)  # noqa: TRY400
      await _rollback_credit_note(ctx, credit_note_id, "je_link_failed", True)
      return after_original(OperationOutcome(ok=False, code="SI_CREDIT_FAILED", details={"step": "credit_journal_entry_link"}))
    credit_note["registration_journal_entry_id"] = journal_entry_id

  # Flip the original; the status guard keeps two concurrent credits from both landing.
  flipped = await update_rows(
    ctx.session,
    "supplier_invoices",
    {"status": "credited", "remaining_amount": 0},
    "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status NOT IN ('credited', 'reversed')",
    {"id": str(original["id"]), "c": company},
    returning="id",
  )
  if flipped.error is not None:
    ctx.log.error(
      "credit: flipping the original to credited failed", error=db_message(flipped.error), supplierInvoiceId=supplier_invoice_id, creditNoteId=credit_note_id
    )
    return after_original(
      OperationOutcome(
        ok=False,
        code="SI_CREDIT_FAILED",
        details={"step": "original_status_flip", "credit_note_id": credit_note_id, "journal_entry_id": journal_entry_id},
      )
    )
  if flipped.first is None:
    ctx.log.warning("credit: race, the original was credited meanwhile; rolling back", supplierInvoiceId=supplier_invoice_id, creditNoteId=credit_note_id)
    if journal_entry_id:
      try:
        await _reverse_own_credit_entry(ctx, journal_entry_id, credit_date, credit_note_id)
      except Exception as rev_err:
        ctx.log.error("credit: storno of the losing credit failed", error=str(rev_err), journalEntryId=journal_entry_id)  # noqa: TRY400
    await _rollback_credit_note(ctx, credit_note_id, "credit_race", journal_entry_id is not None)
    return after_original(OperationOutcome(ok=False, code="SI_CREDIT_ALREADY_CREDITED", details={"reason": "race"}))

  # The document is the credit verifikat's underlag; a failed link is a warning, never a failure.
  if document_id and journal_entry_id:
    doc_link = await update_rows(
      ctx.session,
      "document_attachments",
      # The credit verifikat was booked from this document.
      {"journal_entry_id": journal_entry_id, **link_basis_columns("user_created")},
      "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL",
      {"id": document_id, "c": company},
    )
    if doc_link.error is not None:
      ctx.log.warning(
        "credit: attaching the credit note document to the verifikat failed",
        documentId=document_id,
        journalEntryId=journal_entry_id,
        error=db_message(doc_link.error),
      )
      warnings.append(
        {
          "code": "CREDIT_DOCUMENT_NOT_LINKED",
          "message_sv": "Fakturan krediterades, men kreditfakturans dokument kunde inte kopplas till verifikationen. Koppla det under Bokföring.",
          "message_en": "The invoice was credited, but the credit note document could not be attached to the verifikat. Attach it under Bookkeeping.",
        }
      )

  # A self-billing credit note's document: made from the stored row (its number came from the insert) and archived as the
  # credit verifikat's underlag, or anchored at payment when no verifikat was posted.
  if self_billing is not None:
    archived_id = await self_billing_archive.archive_self_billing_document(
      ctx.session,
      company,
      ctx.user_id,
      ctx.log,
      supplier_invoice_id=credit_note_id,
      invoice={
        "supplier_invoice_number": credit_note["supplier_invoice_number"],
        "invoice_date": credit_note["invoice_date"],
        "due_date": credit_note["due_date"],
        "delivery_date": credit_note.get("delivery_date"),
        "currency": credit_note["currency"],
        "subtotal": credit_note["subtotal"],
        "vat_amount": credit_note["vat_amount"],
        "total": credit_note["total"],
        "is_credit_note": True,
      },
      items=_credit_items_for(credit_note_id, original_items),
      snapshot=self_billing["snapshot"],
      journal_entry_id=journal_entry_id,
    )
    if archived_id is not None:
      credit_note["document_id"] = archived_id
    else:
      warnings.append({**self_billing_archive.SELF_BILL_DOCUMENT_ARCHIVE_FAILED_WARNING})

  # Periodisering: stop the remaining months and storno the posted dissolutions.
  try:
    cancelled = await accruals_service.cancel_schedules_for_source(
      ctx.session, company, ctx.user_id, supplier_invoice_id=str(original["id"]), reversal_date=credit_date
    )
    if cancelled.failed_reversals > 0:
      warnings.append(
        {
          "code": "ACCRUAL_CANCEL_PARTIAL",
          "message_sv": _ACCRUAL_CANCEL_PARTIAL_SV,
          "message_en": (
            "The invoice was credited, but one or more accrual vouchers could not be reversed. The schedule is still active: check Bookkeeping → Accruals."
          ),
        }
      )
  except Exception as err:
    ctx.log.warning("credit: cancelling accrual schedules failed", supplierInvoiceId=supplier_invoice_id, error=str(err))
    warnings.append(
      {
        "code": "ACCRUAL_CANCEL_PARTIAL",
        "message_sv": "Fakturan krediterades, men periodiseringarna kunde inte avslutas. Kontrollera under Bokföring → Periodiseringar.",
        "message_en": "The invoice was credited, but its accrual schedules could not be stopped. Check Bookkeeping → Accruals.",
      }
    )

  # The inbox item is handled: it now points at the credit note.
  if item is not None:
    item_update = await attempt(
      ctx.session,
      """UPDATE invoice_inbox_items SET created_supplier_invoice_id = CAST(:si AS uuid)
          WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND created_supplier_invoice_id IS NULL""",
      {"si": credit_note_id, "id": str(item["id"]), "c": company},
    )
    if item_update.error is not None:
      ctx.log.warning("credit: marking the inbox item handled failed", inboxItemId=item["id"], error=db_message(item_update.error))
    await agent.reject_superseded_inbox_conversions(ctx.session, company, item["id"], credit_note_id)

  try:
    credited = event(SupplierInvoiceCredited(supplier_invoice=original, credit_note=credit_note, company_id=company, user_id=str(ctx.user_id)))
    if emit is not None:
      await emit(credited)
    else:
      await event_bus.emit(credited, session=ctx.session)
  except Exception as err:
    ctx.log.warning("supplier_invoice.credited event emission failed", error=str(err))

  return OperationOutcome(
    ok=True,
    created=True,
    data={
      "credit_note": credit_note,
      "original_id": original["id"],
      "journal_entry_id": journal_entry_id,
      "original_journal_entry_id": original_journal_entry_id,
      "document_id": document_id,
      "inbox_item_id": (item or {}).get("id"),
    },
    warnings=warnings,
  )
