"""Port of src/lib/collections/collected-payments.ts: payments a debtor made to the collections provider instead of to the company.
The provider lists them on the case (`collectedPayments`, its own payment list: never a payment the ledger reported to it), and each
becomes a payment of the invoice on the day the debtor paid:

  settle_invoice_payment(invoice, capital paid, paid at, against the clearing account (default 1689), source 'collections', the
  provider's payment reference)

so the receivable is cleared at the gross capital reduction (Dr 1689 / Cr 1510 under faktureringsmetoden; revenue and VAT on the
receipt date under kontantmetoden, pro rata for a part payment). The payout later clears 1689. Payment rows with source
'collections' are never reported back to the provider (the forwarding triggers skip them) and cannot be removed outside the rebook
(block_delete_collected_payment).

On an invoice written off as a konstaterad kundförlust the money is no payment of the invoice (settle_invoice_payment refuses a
written-off one): it is a recovered loss, booked by record_recovered_loss against the same clearing account with the payment record
as its underlag, and the row points at that decision (write_off_id). It reports output VAT again, so only a person's click books it;
the automatic booking leaves it in needs_review.

Off by default: the rows wait in needs-a-click until a person books them, or the company turned on auto_book_collected_payments.
Either way a refusal (locked period, invoice already paid, another currency) leaves the row in needs_review with the reason, never a
workaround. This is an obligation path: it runs whatever the start gates say.
"""

import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from api.bookkeeping.rows import pg_error_code
from api.common.db import DBContext, set_session_context
from api.common.js_error import js_slice
from api.common.observability.redact import iso_string
from api.common.zod import js_trim
from api.companies.accounting_method import SettingsRead, require_accounting_method
from api.companies.entity_type import resolve_company_entity_type
from api.invoices.collections_payment_record import PaymentRecordModel, archive_payment_record, build_payment_record_model, payment_record_filename
from api.invoices.collections_rows import Row, failure_text, read_row, read_rows, table_of, update_rows
from api.invoices.collections_service_deps import load_connection_by_id
from api.invoices.collections_underlag import link_document_once
from api.invoices.customer_loss import record_recovered_loss
from api.invoices.settle_invoice_payment import settle_invoice_payment
from api.logging import Logger
from api.models.invoicing import InvoicePayment
from api.models.platform import CollectionCollectedPayment
from api.money import round_ore
from api.worker import AsyncSessionMaker

_default_log = structlog.get_logger("collections/collected-payments")

_COLLECTED = table_of(CollectionCollectedPayment)
_PAYMENTS = table_of(InvoicePayment)

COLLECTED_BOOKING_LEASE_MS = 2 * 60_000
"""How long one booking holds its row: far longer than a settlement call takes."""


class ArchiveRecord(Protocol):
  """Renders and archives the payment record (the C voucher's underlag); answers the document id."""

  async def __call__(self, session: AsyncSession, *, company_id: Any, user_id: Any, model: PaymentRecordModel) -> str: ...


type Settle = Callable[..., Awaitable[dict[str, Any]]]
type RecoverLoss = Callable[[AsyncSession, Any, Any, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class _Booking:
  """One claimed row being booked. `user_id` is the person who clicked, None for the automatic booking."""

  session: AsyncSession
  company_id: str
  row: Row
  user_id: str | None
  now: datetime
  log: Logger
  settle: Settle
  recover_loss: RecoverLoss
  archive_record: ArchiveRecord

  def where(self) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return _COLLECTED.c.company_id == self.company_id, _COLLECTED.c.id == self.row["id"]

  async def write(self, values: Mapping[str, Any]) -> None:
    await update_rows(self.session, CollectionCollectedPayment, values, *self.where())

  async def booked(
    self, *, journal_entry_id: str | None, already_booked: bool, invoice_payment_id: str | None = None, write_off_id: str | None = None
  ) -> dict[str, Any]:
    await self.write(
      {
        "status": "booked",
        "invoice_payment_id": invoice_payment_id,
        "write_off_id": write_off_id,
        "journal_entry_id": journal_entry_id,
        "booked_by": self.user_id,
        "booked_at": iso_string(self.now),
        "review_reason": None,
        "booking_lease_until": None,
      }
    )
    return _booked_answer(journal_entry_id, invoice_payment_id, write_off_id, already_booked=already_booked)

  async def review(self, reason: str) -> dict[str, Any]:
    await self.write({"status": "needs_review", "review_reason": js_slice(reason, 200), "booking_lease_until": None})
    self.log.info("collected payment needs review", collectedPaymentId=self.row["id"], reason=reason)
    return {"ok": False, "outcome": "needs_review", "reason": reason}


def _booked_answer(journal_entry_id: str | None, invoice_payment_id: str | None, write_off_id: str | None, *, already_booked: bool) -> dict[str, Any]:
  """`invoicePaymentId` is None when the payment was booked as a recovery: then `writeOffId` is the kundförlust decision."""
  return {
    "ok": True,
    "journalEntryId": journal_entry_id,
    "invoicePaymentId": invoice_payment_id,
    "writeOffId": write_off_id,
    "alreadyBooked": already_booked,
  }


async def load_collected_payment(session: AsyncSession, company_id: Any, payment_id: str) -> Row | None:
  return await read_row(
    session,
    "SELECT * FROM collection_collected_payments WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)",
    c=str(company_id),
    i=payment_id,
  )


async def _find_collections_payment_row(session: AsyncSession, row: Row) -> Row | None:
  """The collections payment row this provider payment already settled the invoice with, if any."""
  return await read_row(
    session,
    """
    SELECT id, journal_entry_id FROM invoice_payments
     WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND source = 'collections' AND external_ref = :ref
    """,
    c=row["company_id"],
    i=row["invoice_id"],
    ref=row["provider_payment_ref"],
  )


async def _voucher(session: AsyncSession, company_id: str, journal_entry_id: str) -> Row | None:
  return await read_row(
    session,
    "SELECT status, voucher_series, voucher_number, reversed_by_id FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)",
    c=company_id,
    i=journal_entry_id,
  )


async def _find_recovery_of(session: AsyncSession, row: Row) -> Row | None:
  """The recovered kundförlust decision this payment was already booked as: a run that recovered the loss and died before recording
  it. The decision names the payment record as its underlag, and its voucher still stands."""
  if not row["payment_record_document_id"]:
    return None
  return await read_row(
    session,
    """
    SELECT w.id, w.journal_entry_id
      FROM invoice_write_offs w JOIN journal_entries je ON je.id = w.journal_entry_id AND je.company_id = w.company_id AND je.status = 'posted'
     WHERE w.company_id = CAST(:c AS uuid) AND w.invoice_id = CAST(:i AS uuid) AND w.kind = 'recovered' AND w.evidence_document_id = CAST(:d AS uuid)
     LIMIT 1
    """,
    c=row["company_id"],
    i=row["invoice_id"],
    d=row["payment_record_document_id"],
  )


async def _remove_stranded_payment_row(session: AsyncSession, company_id: str, payment_row_id: str) -> None:
  """Remove the collections payment row a failed settlement left behind: when settle_invoice_payment loses its race it cancels its
  fresh voucher and removes the row, and a row that outlived that points at a cancelled voucher on an invoice that never reached
  paid. The database lets exactly that row go (block_delete_collected_payment); the payment is then booked again."""
  await session.execute(_PAYMENTS.delete().where(_PAYMENTS.c.company_id == company_id, _PAYMENTS.c.id == payment_row_id, _PAYMENTS.c.source == "collections"))


@dataclass(frozen=True, slots=True)
class _CaseConnection:
  opened_by: str | None
  case_number: str | None
  connection: Row


async def _load_case_connection(session: AsyncSession, row: Row) -> _CaseConnection:
  case = await read_row(
    session,
    """
    SELECT connection_id, opened_by, provider_case_number, provider_case_ref FROM collection_cases
     WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)
    """,
    c=row["company_id"],
    i=row["case_id"],
  )
  if case is None:
    raise RuntimeError(f"collection case {row['case_id']} not found")
  connection = await load_connection_by_id(session, row["company_id"], case["connection_id"])
  if connection is None:
    raise RuntimeError(f"collections connection {case['connection_id']} not found")
  number = case["provider_case_number"]
  return _CaseConnection(case["opened_by"], number if number is not None else case["provider_case_ref"], connection)


async def preview_collected_payment(session: AsyncSession, company_id: Any, payment_id: str) -> dict[str, Any] | None:
  """What booking a collected payment would do, read only: {row, invoiceNumber, clearingAccount}, the clearing account its voucher
  debits being the case's connection's, as the booking reads it. None when the company has no such payment."""
  row = await load_collected_payment(session, company_id, payment_id)
  if row is None:
    return None
  case = await _load_case_connection(session, row)
  invoice = await _record_invoice(session, row)
  return {"row": row, "invoiceNumber": invoice.get("invoice_number"), "clearingAccount": case.connection["clearing_account"]}


def automatic_booking_user(opened_by: str | None, connection: Mapping[str, Any]) -> str:
  """Who a booking is booked as when no person clicked: the person who handed the invoice over, else who set up the connection."""
  return next(user for user in (opened_by, connection["user_id"], connection["consented_by"]) if user is not None)


def _failure_reason(result: Mapping[str, Any]) -> str:
  if result["code"] != "BOOKKEEPING_ERROR":
    return str(result["code"])
  error = result.get("error")
  code = pg_error_code(error) if isinstance(error, DBAPIError) else getattr(error, "code", None)
  return js_slice(code, 200) if isinstance(code, str) else "BOOKKEEPING_ERROR"


# ── The payment record ───────────────────────────────────────────────────────────────────────────────────────


async def _record_invoice(session: AsyncSession, row: Row) -> Row:
  invoice = await read_row(
    session,
    """
    SELECT i.invoice_number, i.currency, c.name AS customer_name
      FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
     WHERE i.company_id = CAST(:c AS uuid) AND i.id = CAST(:i AS uuid)
    """,
    c=row["company_id"],
    i=row["invoice_id"],
  )
  return invoice or {}


async def _user_display_name(session: AsyncSession, user_id: str) -> str:
  """A person's name for the record: full name, else e-mail."""
  profile = await read_row(session, "SELECT full_name, email FROM profiles WHERE id = CAST(:u AS uuid)", u=user_id) or {}
  return js_trim(profile.get("full_name") or "") or js_trim(profile.get("email") or "") or "okänd användare"


def _voucher_label(entry: Row | None) -> str | None:
  if entry is None or not entry["voucher_series"] or entry["voucher_number"] is None:
    return None
  return f"{entry['voucher_series']}{entry['voucher_number']}"


async def _replaced_voucher_label(session: AsyncSession, company_id: str, rebooked_entry_ids: Sequence[str]) -> str | None:
  """The C voucher a rebook reversed last and its storno, as the new payment record names them ("C12, stornerad genom C13"), so the
  rättelse can be followed from the new voucher's underlag too (BFL 5 kap 5 §). None for a payment never rebooked."""
  if not rebooked_entry_ids:
    return None
  entry = await _voucher(session, company_id, rebooked_entry_ids[-1])
  original = _voucher_label(entry)
  if entry is None or original is None or not entry["reversed_by_id"]:
    return original
  storno = _voucher_label(await _voucher(session, company_id, entry["reversed_by_id"]))
  return f"{original}, stornerad genom {storno}" if storno else original


async def _find_unnoted_payment_record(session: AsyncSession, company_id: str, file_name: str) -> str | None:
  """The payment record of this payment an earlier attempt archived but never noted on the row: the system document with the record's
  file name (which carries the invoice, the payment day and the provider's payment reference) that sits on no voucher yet. A record
  already on a voucher (an earlier booking a rebook reversed) never matches."""
  row = await read_row(
    session,
    """
    SELECT id FROM document_attachments
     WHERE company_id = CAST(:c AS uuid) AND file_name = :name AND upload_source = 'system' AND is_current_version AND journal_entry_id IS NULL
     ORDER BY created_at LIMIT 1
    """,
    c=company_id,
    name=file_name,
  )
  return row["id"] if row else None


async def _ensure_payment_record(booking: _Booking, case: _CaseConnection, booked_as: str) -> str:
  """The payment record of a collected payment, archived once: a row that already has one keeps it (a booking refused after the
  archive uses it on the next attempt), so a retry never leaves a second unlinked document behind. Answers the document id."""
  session, row = booking.session, booking.row
  if row["payment_record_document_id"]:
    return str(row["payment_record_document_id"])
  invoice = await _record_invoice(session, row)
  model = build_payment_record_model(
    provider_name=case.connection["display_name"],
    company=await read_row(session, "SELECT company_name, org_number FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=row["company_id"]),
    invoice_number=invoice.get("invoice_number"),
    customer_name=invoice.get("customer_name"),
    case_number=case.case_number,
    payment=row,
    currency=invoice.get("currency") or "SEK",
    clearing_account=case.connection["clearing_account"],
    booked_at=booking.now,
    booked_by=await _user_display_name(session, booked_as),
    automatic=booking.user_id is None,
    replaces=await _replaced_voucher_label(session, row["company_id"], row["rebooked_entry_ids"]),
  )
  document_id = await _find_unnoted_payment_record(session, row["company_id"], payment_record_filename(model))
  if document_id is None:
    document_id = await booking.archive_record(session, company_id=row["company_id"], user_id=booked_as, model=model)
  await booking.write({"payment_record_document_id": document_id})
  return document_id


# ── The booking ──────────────────────────────────────────────────────────────────────────────────────────────


async def _claim(session: AsyncSession, company_id: str, row: Row, now: datetime) -> bool:
  """Take the row's lease: free when it was never taken or has run out."""
  until = _COLLECTED.c.booking_lease_until
  claimed = await update_rows(
    session,
    CollectionCollectedPayment,
    {"booking_lease_until": now + timedelta(milliseconds=COLLECTED_BOOKING_LEASE_MS)},
    _COLLECTED.c.company_id == company_id,
    _COLLECTED.c.id == row["id"],
    _COLLECTED.c.status.in_(["pending", "needs_review"]),
    until.is_(None) | (until < now),
  )
  return bool(claimed)


async def _finish_earlier_run(booking: _Booking) -> dict[str, Any] | None:
  """What an earlier run already booked and died before recording: recorded, never settled or recovered twice."""
  session, row = booking.session, booking.row
  existing = await _find_collections_payment_row(session, row)
  if existing:
    entry_id = existing["journal_entry_id"]
    voucher = await _voucher(session, booking.company_id, entry_id) if entry_id else None
    status = voucher["status"] if voucher else None
    if status == "posted":
      # The payment record may be missing (never archived, or never linked): finish it.
      record_id = row["payment_record_document_id"]
      if record_id is None:
        case = await _load_case_connection(session, row)
        record_id = await _ensure_payment_record(booking, case, booking.user_id or automatic_booking_user(case.opened_by, case.connection))
      await link_document_once(session, booking.company_id, record_id, entry_id, booking.log)
      return await booking.booked(invoice_payment_id=existing["id"], journal_entry_id=entry_id, already_booked=True)
    # Never booked on a voucher the books do not hold: a row with no posted voucher that no failed settlement explains waits for a
    # person.
    if status != "cancelled":
      booking.log.warning("collections payment row without a posted voucher", collectedPaymentId=row["id"], voucherStatus=status)
      return await booking.review("INVOICE_PAID_BOOK_FAILED")
    # A settlement that lost its race: its voucher is cancelled, the row goes, the payment is booked below.
    await _remove_stranded_payment_row(session, booking.company_id, existing["id"])
    booking.log.warning("stranded collections payment row removed", collectedPaymentId=row["id"], invoicePaymentId=existing["id"])

  recovered = await _find_recovery_of(session, row)
  if recovered:
    await link_document_once(session, booking.company_id, row["payment_record_document_id"], recovered["journal_entry_id"], booking.log)
    return await booking.booked(write_off_id=recovered["id"], journal_entry_id=recovered["journal_entry_id"], already_booked=True)
  return None


async def _load_invoice(session: AsyncSession, company_id: str, invoice_id: str) -> Row | None:
  """The invoice with its customer's name and its items, as the settlement takes it."""
  invoice = await read_row(session, "SELECT * FROM invoices WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)", c=company_id, i=invoice_id)
  if invoice is None:
    return None
  customer = await read_row(session, "SELECT name FROM customers WHERE id = CAST(:i AS uuid)", i=invoice["customer_id"]) if invoice["customer_id"] else None
  items = await read_rows(session, "SELECT * FROM invoice_items WHERE invoice_id = CAST(:i AS uuid)", i=invoice_id)
  return {**invoice, "customer": customer, "items": items}


async def _book(booking: _Booking) -> dict[str, Any]:
  session, company_id, row = booking.session, booking.company_id, booking.row
  finished = await _finish_earlier_run(booking)
  if finished is not None:
    return finished

  capital = round_ore(row["capital_paid"])
  if capital <= 0:
    return await booking.review("NO_CAPITAL")
  case = await _load_case_connection(session, row)
  invoice = await _load_invoice(session, company_id, row["invoice_id"])
  if invoice is None:
    return await booking.review("INVOICE_NOT_FOUND")
  if invoice["currency"] != "SEK":
    return await booking.review("CURRENCY_NOT_SEK")

  settings = await read_row(session, "SELECT accounting_method, entity_type FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=company_id)
  # Fail closed: a missing row is no more "accrual" than a failed read is.
  accounting_method = require_accounting_method(SettingsRead(data=settings))
  entity_type = await resolve_company_entity_type(session, company_id, settings["entity_type"] if settings else None)

  # A written-off invoice: återvunnen kundförlust, never automatic.
  written_off = invoice["status"] == "written_off"
  if written_off and booking.user_id is None:
    return await booking.review("WRITTEN_OFF_RECOVERY")

  user_id = booking.user_id or automatic_booking_user(case.opened_by, case.connection)
  # The underlag first (BFL 5 kap 6 and 7 §§): no C voucher without its payment record. A refused booking leaves the record archived
  # on the row, unlinked: the next attempt uses it.
  record_id = await _ensure_payment_record(booking, case, user_id)
  clearing_account = case.connection["clearing_account"]

  if written_off:
    outcome = await booking.recover_loss(
      session,
      company_id,
      user_id,
      {
        "invoiceId": row["invoice_id"],
        "amount": capital,
        "entryDate": row["paid_at"],
        "paymentAccount": clearing_account,
        "reason": f"Inbetalning via inkasso, betalningsreferens {row['provider_payment_ref']}",
        "decidedBy": user_id,
        "fromCollectedPayment": True,
        "evidenceDocumentId": record_id,
      },
    )
    if not outcome["ok"]:
      return await booking.review(outcome["code"])
    if outcome["journalEntryId"]:
      await link_document_once(session, company_id, record_id, outcome["journalEntryId"], booking.log)
    booking.log.info("collected payment booked as a recovered customer loss", collectedPaymentId=row["id"], journalEntryId=outcome["journalEntryId"])
    return await booking.booked(write_off_id=outcome["writeOffId"], journal_entry_id=outcome["journalEntryId"], already_booked=False)

  result = await booking.settle(
    session,
    company_id,
    user_id,
    invoice=invoice,
    payment_amount_in_invoice_currency=capital,
    payment_date=row["paid_at"],
    accounting_method=accounting_method,
    entity_type=entity_type,
    settlement_account_number=clearing_account,
    payment_source="collections",
    external_ref=row["provider_payment_ref"],
  )
  if not result["ok"]:
    return await booking.review(_failure_reason(result))
  entry_id = str(result["journalEntryId"]) if result["journalEntryId"] else None
  payment_row = await _find_collections_payment_row(session, row)
  if payment_row is None:
    raise RuntimeError(f"collected payment {row['id']} settled without a payment row")
  if entry_id:
    await link_document_once(session, company_id, record_id, entry_id, booking.log)
  booking.log.info("collected payment booked", collectedPaymentId=row["id"], journalEntryId=entry_id)
  return await booking.booked(invoice_payment_id=payment_row["id"], journal_entry_id=entry_id, already_booked=False)


async def book_collected_payment(
  session: AsyncSession,
  company_id: Any,
  payment_id: str,
  *,
  user_id: Any,
  log: Logger | None = None,
  now: datetime | None = None,
  settle: Settle = settle_invoice_payment,
  recover_loss: RecoverLoss = record_recovered_loss,
  archive_record: ArchiveRecord = archive_payment_record,
) -> dict[str, Any]:
  """Book one collected payment. `user_id` is the person who clicked, None for the automatic booking. Safe to call twice: a row
  already booked answers alreadyBooked, a booking in flight answers busy, and a payment the invoice already carries is recorded
  without a second voucher.

  Answers `{ok: True, journalEntryId, invoicePaymentId, writeOffId, alreadyBooked}`, or `{ok: False, outcome}` with outcome
  'needs_review' (plus `reason`), 'not_found', 'ignored' or 'busy'. A failure undoes what the booking wrote and leaves the row for the
  next attempt."""
  current = now or datetime.now(UTC)
  row = await load_collected_payment(session, company_id, payment_id)
  if row is None:
    return {"ok": False, "outcome": "not_found"}
  if row["status"] == "booked" and (row["invoice_payment_id"] or row["write_off_id"]):
    return _booked_answer(row["journal_entry_id"], row["invoice_payment_id"], row["write_off_id"], already_booked=True)
  if row["status"] == "ignored":
    return {"ok": False, "outcome": "ignored"}
  if not await _claim(session, str(company_id), row, current):
    return {"ok": False, "outcome": "busy"}

  booking = _Booking(
    session=session,
    company_id=str(company_id),
    row=row,
    user_id=str(user_id) if user_id else None,
    now=current,
    log=log or _default_log,
    settle=settle,
    recover_loss=recover_loss,
    archive_record=archive_record,
  )
  try:
    async with session.begin_nested():
      return await _book(booking)
  except Exception:
    # Leave the row for the next attempt; the lease would block it otherwise.
    with suppress(Exception):
      async with session.begin_nested():
        await booking.write({"booking_lease_until": None})
    raise


async def load_unbooked_collected_payments(
  session: AsyncSession,
  *,
  company_ids: Sequence[str] | None = None,
  case_ids: Sequence[str] | None = None,
  statuses: Sequence[str] = ("pending",),
  limit: int = 100,
) -> list[Row]:
  """The collected payments still waiting for the books, oldest first."""
  return await read_rows(
    session,
    """
    SELECT * FROM collection_collected_payments
     WHERE status = ANY(CAST(:statuses AS text[]))
       AND (CAST(:companies AS uuid[]) IS NULL OR company_id = ANY(CAST(:companies AS uuid[])))
       AND (CAST(:cases AS uuid[]) IS NULL OR case_id = ANY(CAST(:cases AS uuid[])))
     ORDER BY paid_at LIMIT :limit
    """,
    statuses=list(statuses),
    companies=list(company_ids) if company_ids is not None else None,
    cases=list(case_ids) if case_ids is not None else None,
    limit=limit,
  )


def _monotonic_ms() -> float:
  return time.monotonic() * 1000


async def auto_book_collected_payments(
  *,
  limit: int = 50,
  budget_ms: float = float("inf"),
  clock: Callable[[], float] = _monotonic_ms,
  log: Logger | None = None,
  **booking: Any,
) -> dict[str, int]:
  """The automatic booking of collected payments, for the companies that turned it on (auto_book_collected_payments). Called from the
  sync run; a failure on one row never stops the rest. The companies come first: payments that wait for a person's click in other
  companies never crowd them out. Nothing new starts once `budget_ms` (the sync run's time left) is spent. Opens its own sessions, one
  per payment; `booking` passes on to book_collected_payment.

  Answers {booked, needsReview, skipped, failed, deferred (left for the next run because the budget was spent)}."""
  summary = dict.fromkeys(("booked", "needsReview", "skipped", "failed", "deferred"), 0)
  started = clock()
  async with AsyncSessionMaker() as session:
    companies = await read_rows(session, "SELECT DISTINCT company_id FROM collection_connections WHERE auto_book_collected_payments LIMIT 1000")
    if not companies:
      return summary
    pending = await load_unbooked_collected_payments(session, company_ids=[c["company_id"] for c in companies], limit=limit)
  for payment in pending:
    if clock() - started >= budget_ms:
      summary["deferred"] += 1
      continue
    try:
      async with AsyncSessionMaker() as session:
        await set_session_context(session, DBContext(company_id=UUID(payment["company_id"]), actor_type="cron"))
        result = await book_collected_payment(session, payment["company_id"], payment["id"], user_id=None, log=log, **booking)
      summary["booked" if result["ok"] else "needsReview" if result["outcome"] == "needs_review" else "skipped"] += 1
    except Exception as error:
      summary["failed"] += 1
      (log or _default_log).warning("automatic booking of a collected payment failed", collectedPaymentId=payment["id"], error=failure_text(error))
  return summary
