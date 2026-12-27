# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""Credit an issued customer invoice with a kreditfaktura (port of src/lib/invoices/credit-invoice.ts): one implementation
behind every door. The dashboard creates the credit note as a draft (create_credit_note_draft) and issues it when the user
marks it sent (issue_credit_note_draft); the v1 route and the MCP executor do both in one call (credit_invoice).

The credit note gets its own number (KR-<the original's number>), refers to the original and mirrors it line for line with
negated amounts (ML 17 kap 22-23 §), so its verifikat is the exact mirror of the original's. It is dated today in
Stockholm, whose period is checked before anything is written. Issue is fail closed: the original is credited only after
the verifikat exists, and a draft whose verifikat could not be posted goes back to draft for a retry.

A deferred-booking original that was never booked is booked first, on its own date, through the Bokför step (accounted#45);
when it cannot be booked the credit is refused before anything is written."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.booking_mode import credit_books_original_first, credit_note_needs_journal_entry
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.creditable_statuses import is_creditable_invoice_status
from api.bookkeeping.rows import pg_error_code, pg_row
from api.common.dates import today_iso_stockholm
from api.companies.entity_type import resolve_company_entity_type
from api.invoices.book_service import book_invoice
from api.invoices.build_credit_note import build_credit_note_fields, build_credit_note_item, credit_note_number, credit_note_original_reference
from api.invoices.collection_forward_hook import schedule_collection_forward_drain
from api.invoices.drafts import insert_invoice_items
from api.invoices.insert_row import insert_returning
from api.invoices.issue_and_book import InvoiceDeliverySnapshotError, IssuePartialFailure, archive_issued_invoice_pdf, record_manual_invoice_delivery
from api.invoices.issue_credit_note import CreditNoteIssueFailure, credit_issue_failure_code, issue_credit_note, original_booking_refusal
from api.invoices.rows import CUSTOMER_JSON, ITEMS_JSON, select_one
from api.money import to_double
from api.public_v1 import service as public_v1

# CREDIT_ROW_SELECT: the joined row a credit note is created and issued from.
_CREDIT_ROW_SELECT = f"SELECT i.*, {CUSTOMER_JSON} AS customer, {ITEMS_JSON} AS items FROM invoices i"


@dataclass(frozen=True, slots=True)
class CreditRefusal:
  code: str
  details: dict[str, Any] | None = None


def credit_note_refusal(original: Mapping[str, Any]) -> CreditRefusal | None:
  """Why an invoice cannot be credited, or None when it can: the one guard list every door runs, MCP staging included.
  `original` must hold its total: that is how a credit note without a link to its original is recognised."""
  if original.get("document_type") and original["document_type"] != "invoice":
    return CreditRefusal("INVOICE_CREDIT_NOT_INVOICE", {"document_type": original["document_type"]})
  # A credit note is document_type 'invoice' too: crediting it would post a second reversal of the same sale. One
  # imported without a link to its original is recognised by its total below zero, whatever status the import gave it.
  if is_credit_note_document(original):
    return CreditRefusal("INVOICE_CREDIT_NOT_INVOICE", {"reason": "credit_note"})
  if original["status"] == "credited":
    return CreditRefusal("INVOICE_CREDIT_ALREADY_CREDITED")
  # 'partially_paid' is a known gap, not a rule: issue_credit_note flips the original to 'credited' with the same
  # three-status compare-and-set AFTER the reversing verifikat is posted, so widening only this check would strand an
  # immutable voucher. 'draft' and 'cancelled' are refused either way.
  if not is_creditable_invoice_status(original["status"]):
    return CreditRefusal("INVOICE_CREDIT_NOT_SENT", {"current_status": original["status"]})
  # A refused ROT/RUT share booked onto the customer (rot_rut_reclaim) moved kronor from 1513 to 1510 after issue; the
  # credit note reverses the issue-time split. Reverse the reclaim voucher first.
  reclaimed = original.get("deduction_reclaimed_total")
  if to_double(reclaimed or 0) > 0:
    return CreditRefusal("INVOICE_CREDIT_ROT_RUT_RECLAIMED", {"deduction_reclaimed_total": reclaimed})
  # Self-billed originals carry their number in external_invoice_number (#1820).
  if not credit_note_original_reference(original):
    return CreditRefusal("INVOICE_CREDIT_NO_NUMBER")
  return None


@dataclass(frozen=True, slots=True)
class CreditNoteDraftResult:
  """CreditNoteDraftResult: ok with the credit note (customer and items joined) and how it came about ('created',
  'existing', 'reopened'); or a `code` (DB_ERROR, INVOICE_CREATE_INSERT_FAILED, INVOICE_CREATE_ITEMS_FAILED,
  INVOICE_CREDIT_UNDONE_BEFORE) and the database's error."""

  ok: bool
  credit_note: dict[str, Any] | None = None
  outcome: str | None = None
  code: str | None = None
  db_error: Exception | None = None


async def create_credit_note_draft(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, original: Mapping[str, Any], *, reason: str | None = None, log: Any
) -> CreditNoteDraftResult:
  """createCreditNoteDraft: the credit note of `original` (its items joined) as a draft, created once: an existing one is
  returned (idempotent), a cancelled draft that was never booked is reopened so its deterministic KR number is reused, and
  a half-written one (items failed) is removed again. A credit note whose credit was undone is never reopened: it was
  issued, and it keeps its number. The caller has run credit_note_refusal. Until issue_credit_note_draft nothing is booked
  and the original keeps its status."""
  original_ref = credit_note_original_reference(original) or ""
  today = today_iso_stockholm()
  company = str(company_id)

  async def existing_credit_note() -> dict[str, Any] | None:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text(f"{_CREDIT_ROW_SELECT} WHERE i.credited_invoice_id = CAST(:o AS uuid) AND i.company_id = CAST(:c AS uuid) AND i.creation_complete = true"),
            {"o": str(original["id"]), "c": company},
          )
        )
        .mappings()
        .all()
      )
    if len(rows) > 1:
      # .maybeSingle() on several rows is PostgREST's PGRST116.
      raise RuntimeError("JSON object requested, multiple (or no) rows returned")
    return pg_row(rows[0]) if rows else None

  async def credit_row(credit_note_id: str, extra: str = "") -> dict[str, Any] | None:
    async with session.begin_nested():
      return await select_one(
        session, f"{_CREDIT_ROW_SELECT} WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid){extra}", {"id": credit_note_id, "c": company}
      )

  try:
    existing = await existing_credit_note()
  except (DBAPIError, RuntimeError) as e:
    log.error("failed to check for an existing credit note", error=repr(e))
    return CreditNoteDraftResult(ok=False, code="DB_ERROR", db_error=e)
  if existing is not None:
    if existing.get("credit_undone_at"):
      return CreditNoteDraftResult(ok=False, code="INVOICE_CREDIT_UNDONE_BEFORE")
    if existing["status"] != "cancelled" or existing.get("journal_entry_id"):
      return CreditNoteDraftResult(ok=True, credit_note=existing, outcome="existing")
    try:
      async with session.begin_nested():
        await session.execute(
          text("""
            UPDATE invoices SET status = 'draft', invoice_date = CAST(:d AS date), due_date = CAST(:d AS date), notes = :notes,
                   ore_rounding = :ore, updated_at = :now
            WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'cancelled'
          """),
          {
            "d": date.fromisoformat(today),
            "notes": reason or f"Krediterar faktura {original_ref}",
            # A draft written before the builder carried it (crm#1480).
            "ore": original.get("ore_rounding"),
            "now": datetime.now(UTC),
            "id": str(existing["id"]),
            "c": company,
          },
        )
    except DBAPIError as e:
      log.error("failed to reopen cancelled credit note draft", error=repr(e))
      return CreditNoteDraftResult(ok=False, code="DB_ERROR", db_error=e)
    try:
      reopened = await credit_row(str(existing["id"]))
    except DBAPIError as e:
      return CreditNoteDraftResult(ok=False, code="DB_ERROR", db_error=e)
    if reopened is None:
      return CreditNoteDraftResult(ok=False, code="DB_ERROR", db_error=RuntimeError("Credit note draft not found"))
    return CreditNoteDraftResult(ok=True, credit_note=reopened, outcome="reopened")

  try:
    async with session.begin_nested():
      credit_note = await insert_returning(
        session,
        "invoices",
        {
          "user_id": str(user_id),
          "company_id": company,
          "invoice_number": credit_note_number(original_ref),
          **build_credit_note_fields(original, original_reference=original_ref, reason=reason, today=today),
          "status": "draft",
          "creation_complete": False,
        },
      )
  except DBAPIError as e:
    if pg_error_code(e) == "23505":
      # A concurrent credit of the same original won: return its note.
      try:
        raced = await existing_credit_note()
      except (DBAPIError, RuntimeError):
        raced = None
      if raced is not None and raced.get("credit_undone_at"):
        return CreditNoteDraftResult(ok=False, code="INVOICE_CREDIT_UNDONE_BEFORE")
      if raced is not None:
        return CreditNoteDraftResult(ok=True, credit_note=raced, outcome="existing")
    log.error("credit note insert failed", error=repr(e))
    return CreditNoteDraftResult(ok=False, code="INVOICE_CREATE_INSERT_FAILED", db_error=e)
  credit_note_id = str(credit_note["id"])

  try:
    async with session.begin_nested():
      await insert_invoice_items(session, credit_note_id, [build_credit_note_item(credit_note_id, item) for item in original.get("items") or []])
  except DBAPIError as e:
    try:
      async with session.begin_nested():
        await session.execute(
          text("DELETE FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND creation_complete = false"),
          {"id": credit_note_id, "c": company},
        )
    except DBAPIError as cleanup_error:
      log.error("failed to clean up incomplete credit note", error=repr(cleanup_error), creditNoteId=credit_note_id)
    log.error("credit note items insert failed; rolled back", error=repr(e), creditNoteId=credit_note_id)
    return CreditNoteDraftResult(ok=False, code="INVOICE_CREATE_ITEMS_FAILED", db_error=e)

  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          UPDATE invoices SET creation_complete = true, updated_at = :now
          WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND creation_complete = false
        """),
        {"now": datetime.now(UTC), "id": credit_note_id, "c": company},
      )
  except DBAPIError as e:
    log.error("failed to mark credit note creation complete", error=repr(e), creditNoteId=credit_note_id)
    return CreditNoteDraftResult(ok=False, code="INVOICE_CREATE_ITEMS_FAILED")

  try:
    complete = await credit_row(credit_note_id, " AND i.creation_complete = true")
  except DBAPIError as e:
    log.error("failed to read completed credit note", error=repr(e))
    complete = None
  if complete is None:
    return CreditNoteDraftResult(ok=False, code="INVOICE_CREATE_ITEMS_FAILED")
  return CreditNoteDraftResult(ok=True, credit_note=complete, outcome="created")


@dataclass(slots=True)
class IssueCreditNoteDraftResult:
  """IssueCreditNoteDraftResult: ok with the verifikat and the partial failures, or a registry `code`. With
  INVOICE_CREDIT_REPAIR_REQUIRED, `journal_entry_id` is the verifikat that posted. `original_journal_entry_id` is the
  original's own verifikat when the issue booked it first (accounted#45), also before a failure."""

  ok: bool
  journal_entry_id: str | None = None
  partial_failures: list[IssuePartialFailure] = field(default_factory=list)
  original_journal_entry_id: str | None = None
  code: str | None = None
  details: dict[str, Any] | None = None
  failures: list[CreditNoteIssueFailure] = field(default_factory=list)


async def issue_credit_note_draft(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  credit_note: dict[str, Any],
  settings: Mapping[str, Any],
  log: Any,
  record_delivery: bool,
) -> IssueCreditNoteDraftResult:
  """issueCreditNoteDraft: compare-and-set the draft to 'sent' (skipped when it already is, the repair of an earlier
  incomplete issue), post the reversing verifikat and flip the original through issue_credit_note, and put it back to draft
  when no verifikat could be posted. Then the PDF is archived as underlag and, when asked, the manual delivery recorded.

  `credit_note` has customer and items joined. `record_delivery` records a manual delivery once this call issued the draft
  ("Markera som skickad"); off where the credit note is issued without being delivered (v1 credit, MCP)."""
  accounting_method = settings.get("accounting_method") or "accrual"
  entity_type = await resolve_company_entity_type(session, company_id, settings.get("entity_type"))
  credit_note_id = str(credit_note["id"])

  original = await select_one(
    session,
    "SELECT id, invoice_number, external_invoice_number, status, journal_entry_id, paid_at, paid_amount, total FROM invoices "
    + "WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": str(credit_note["credited_invoice_id"]), "c": str(company_id)},
  )
  if original is None:
    return IssueCreditNoteDraftResult(ok=False, code="INVOICE_CREDIT_ORIGINAL_NOT_FOUND")
  # Self-billed originals carry their number in external_invoice_number (invoice_number is null by design); without the
  # fallback the credit-note PDF loses its ML 17 kap 22 reference to the original (issue #1820).
  original_invoice_number = original.get("invoice_number") if original.get("invoice_number") is not None else original.get("external_invoice_number")

  journal_entry_required = credit_note_needs_journal_entry(accounting_method, original)
  is_recovery = credit_note.get("status") == "sent"
  if is_recovery and original.get("status") == "credited" and (not journal_entry_required or bool(credit_note.get("journal_entry_id"))):
    return IssueCreditNoteDraftResult(ok=False, code="INVOICE_CREDIT_ALREADY_ISSUED")

  # Compare-and-set prevents two concurrent requests from posting two journal entries for the same draft.
  status_flipped = False
  if not is_recovery:
    try:
      async with session.begin_nested():
        flipped = (
          await session.execute(
            text("UPDATE invoices SET status = 'sent' WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'draft' RETURNING id"),
            {"i": credit_note_id, "c": str(company_id)},
          )
        ).all()
    except DBAPIError as e:
      log.error("credit note status update to sent failed", error=str(e.orig))
      return IssueCreditNoteDraftResult(ok=False, code="INVOICE_MARK_SENT_STATUS_FAILED")
    if not flipped:
      return IssueCreditNoteDraftResult(ok=False, code="INVOICE_MARK_SENT_RACE")
    status_flipped = True

  issued = await issue_credit_note(
    session,
    company_id=company_id,
    user_id=user_id,
    credit_note=credit_note,
    original_invoice=original,
    entity_type=entity_type,
    accounting_method=accounting_method,
    defer_invoice_booking=bool(settings.get("defer_invoice_booking")),
    log=log,
  )
  # Issued: when the credited invoice is under collection, a database trigger queued the credit note for the provider.
  schedule_collection_forward_drain(company_id)

  if not issued.complete:
    # If no immutable entry was created, restoring the draft is safe and lets the user fix the period/account issue.
    if status_flipped and issued.journal_entry_required and not issued.journal_entry_id:
      async with session.begin_nested():
        await session.execute(
          text("""
            UPDATE invoices SET status = 'draft'
            WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'sent' AND journal_entry_id IS NULL
          """),
          {"i": credit_note_id, "c": str(company_id)},
        )
    code, details = credit_issue_failure_code(issued)
    return IssueCreditNoteDraftResult(
      ok=False,
      code=code,
      details=details,
      failures=issued.failures,
      journal_entry_id=issued.journal_entry_id,
      original_journal_entry_id=issued.original_journal_entry_id,
    )

  partial_failures = [IssuePartialFailure(step=failure.step, reason=failure.reason) for failure in issued.failures]
  # Credit notes are real invoices (document_type 'invoice'), so this mirrors the invoice path.
  if not credit_note.get("document_type") or credit_note.get("document_type") == "invoice":
    pdf_failure = await archive_issued_invoice_pdf(
      session,
      company_id=company_id,
      user_id=user_id,
      invoice=credit_note,
      settings=settings,
      journal_entry_id=issued.journal_entry_id,
      original_invoice_number=original_invoice_number,
      log=log,
    )
    if pdf_failure:
      partial_failures.append(pdf_failure)

  if status_flipped and record_delivery:
    try:
      await record_manual_invoice_delivery(session, company_id=company_id, user_id=user_id, invoice_id=credit_note_id)
    except InvoiceDeliverySnapshotError as err:
      log.error("failed to record manual invoice delivery", error=str(err))
      partial_failures.append(IssuePartialFailure(step="delivery_history", reason="Utskicket kunde inte sparas i fakturans historik."))

  return IssueCreditNoteDraftResult(
    ok=True,
    journal_entry_id=issued.journal_entry_id,
    partial_failures=partial_failures,
    original_journal_entry_id=issued.original_journal_entry_id,
  )


@dataclass(slots=True)
class CreditInvoiceResult:
  """CreditInvoiceResult: ok with the credit note and its verifikat, or (dry_run) with the `preview`; else a registry
  `code`. `error` is the database failure behind UNKNOWN_ERROR and the insert codes, `failures` the issue steps that failed,
  and `posted_ids` names the verifikat that stand after a failure. `original_journal_entry_id` is the original's own
  verifikat when the credit booked it first (accounted#45)."""

  ok: bool
  dry_run: bool = False
  preview: dict[str, Any] | None = None
  credit_note_id: str | None = None
  journal_entry_id: str | None = None
  partial_failures: list[IssuePartialFailure] = field(default_factory=list)
  original_journal_entry_id: str | None = None
  code: str | None = None
  details: dict[str, Any] | None = None
  error: Exception | None = None
  failures: list[CreditNoteIssueFailure] = field(default_factory=list)
  posted_ids: dict[str, str] | None = None


# What the v1 and MCP doors add to a credit that went through: the one-call credit issues and books the credit note and
# delivers nothing. The dashboard sends or marks the draft itself, which records the delivery.
CREDIT_NOTE_NOT_DELIVERED = {
  "code": "CREDIT_NOTE_NOT_DELIVERED",
  "message": "Kreditfakturan är utfärdad och bokförd men har inte skickats till kunden. Skicka PDF:en själv.",
}


async def credit_invoice(
  session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, log: Any, invoice_id: str, reason: str | None = None, dry_run: bool = False
) -> CreditInvoiceResult:
  """creditInvoice: credit `invoice_id` in one call: the refusal, the period of today when a verifikat is needed, the
  Bokför step's dry run for a deferred original that is still unbooked, the draft, its issue. A dry run answers the credit
  note it would issue and writes nothing."""
  company = str(company_id)
  try:
    async with session.begin_nested():
      original = await select_one(
        session, f"{_CREDIT_ROW_SELECT} WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)", {"id": str(invoice_id), "c": company}
      )
  except DBAPIError as e:
    return CreditInvoiceResult(ok=False, code="UNKNOWN_ERROR", error=e)
  if original is None:
    return CreditInvoiceResult(ok=False, code="INVOICE_CREDIT_ORIGINAL_NOT_FOUND")
  original_id = str(original["id"])

  refusal = credit_note_refusal(original)
  if refusal:
    return CreditInvoiceResult(ok=False, code=refusal.code, details=refusal.details)

  try:
    async with session.begin_nested():
      settings = await select_one(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company})
  except DBAPIError as e:
    return CreditInvoiceResult(ok=False, code="UNKNOWN_ERROR", error=e)
  if settings is None:
    return CreditInvoiceResult(ok=False, code="INVOICE_SEND_COMPANY_SETTINGS_MISSING")
  accounting_method = settings.get("accounting_method") or "accrual"
  # A credit note reverses whatever actually reached the ledger: always under faktureringsmetoden, under kontantmetoden
  # once the original was paid (issue #2552).
  journal_entry_required = credit_note_needs_journal_entry(accounting_method, original)
  books_original_first = credit_books_original_first(settings, original)

  # Fail closed before anything is written. A missing period refuses too: the entry builder would book nothing.
  today = today_iso_stockholm()
  if journal_entry_required:
    period_refusal = await _credit_period_refusal(session, company_id, today)
    if period_refusal:
      return CreditInvoiceResult(ok=False, code=period_refusal.code, details=period_refusal.details)

  # The Bokför step's dry run is every check that booking the original runs (its date's lock, a fiscal year, the accounts
  # the lines need) and writes nothing: a refusal there refuses the credit before the draft exists.
  original_entry_preview: Any = None
  if books_original_first:
    original_booking = await book_invoice(session, company_id=company_id, user_id=user_id, log=log, invoice_id=original_id, dry_run=True)
    if not original_booking.ok:
      if original_booking.code != "INVOICE_BOOK_ALREADY_BOOKED":
        booking_refusal = original_booking_refusal(original_id, original_booking)
        return CreditInvoiceResult(ok=False, code=booking_refusal.code, details=booking_refusal.details)
    elif original_booking.dry_run:
      original_entry_preview = (original_booking.preview or {}).get("journal_entry")

  original_ref = credit_note_original_reference(original) or ""
  if dry_run:
    fields = build_credit_note_fields(original, original_reference=original_ref, reason=reason, today=today)
    del fields["deduction_personnummer_encrypted"]
    preview: dict[str, Any] = {
      "id": "(allocated on commit)",
      "invoice_number": credit_note_number(original_ref),
      "status": "sent",
      "document_type": "invoice",
      **fields,
      "items": [{k: v for k, v in build_credit_note_item("", item).items() if k != "invoice_id"} for item in original.get("items") or []],
      "would_create_journal_entry": journal_entry_required,
      # accounted#45: the original's own verifikat posts first, on its date.
      **({"would_book_original_first": True, "original_journal_entry": original_entry_preview} if books_original_first else {}),
      "accounting_method": accounting_method,
      "original_invoice_number": original_ref,
    }
    return CreditInvoiceResult(ok=True, dry_run=True, preview=preview)

  draft = await create_credit_note_draft(session, company_id, user_id, original, reason=reason, log=log)
  if not draft.ok or draft.credit_note is None:
    pg_code = pg_error_code(draft.db_error) if isinstance(draft.db_error, DBAPIError) else None
    return CreditInvoiceResult(
      ok=False,
      code="UNKNOWN_ERROR" if draft.code == "DB_ERROR" else draft.code,
      details=None if draft.db_error is None else {"pg_code": pg_code} if pg_code else {},
      error=draft.db_error,
    )
  credit_note = draft.credit_note
  credit_note_id = str(credit_note["id"])

  # An existing draft from an earlier day books on its own date: check it.
  credit_date = str(credit_note["invoice_date"])[:10]
  if journal_entry_required and credit_note["status"] == "draft" and credit_date != today:
    period_refusal = await _credit_period_refusal(session, company_id, credit_date)
    if period_refusal:
      return CreditInvoiceResult(ok=False, code=period_refusal.code, details=period_refusal.details)

  issued = await issue_credit_note_draft(
    session, company_id=company_id, user_id=user_id, credit_note=credit_note, settings=settings, log=log, record_delivery=False
  )
  if not issued.ok:
    posted: dict[str, str] = {}
    if issued.code == "INVOICE_CREDIT_REPAIR_REQUIRED" and issued.journal_entry_id:
      posted["journal_entry_id"] = issued.journal_entry_id
    if issued.original_journal_entry_id:
      # Booked by this credit (accounted#45): that verifikat stands, and a retry posts only the credit.
      posted["original_journal_entry_id"] = issued.original_journal_entry_id
    return CreditInvoiceResult(
      ok=False,
      code=issued.code,
      details=issued.details,
      failures=issued.failures,
      posted_ids={"credit_note_id": credit_note_id, "original_invoice_id": original_id, **posted} if posted else None,
    )

  return CreditInvoiceResult(
    ok=True,
    credit_note_id=credit_note_id,
    journal_entry_id=issued.journal_entry_id,
    partial_failures=issued.partial_failures,
    original_journal_entry_id=issued.original_journal_entry_id,
  )


async def _credit_period_refusal(session: AsyncSession, company_id: UUID | str, day: str) -> CreditRefusal | None:
  """INVOICE_CREDIT_PERIOD_LOCKED when `day` cannot take the reversing verifikat."""
  verdict = await public_v1.check_period_lock(session, company_id, day)
  if not verdict.get("locked") and verdict.get("reason") != "no_fiscal_period":
    return None
  details: dict[str, Any] = {"reason": verdict.get("reason")}
  if verdict.get("fiscal_period_id"):
    details["fiscal_period_id"] = verdict["fiscal_period_id"]
  return CreditRefusal("INVOICE_CREDIT_PERIOD_LOCKED", {**details, "invoice_date": day})
