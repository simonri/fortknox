"""Link an EXISTING credit note to the EXISTING invoice it credits (crm#1852, src/lib/invoices/link-credit-note.ts).

A kreditfaktura names the invoice it changes (ML 2023:200 17 kap 22-23 §§). One issued here carries that as
credited_invoice_id from the start. One that arrived another way (imported at a system change with the reference only in
free text) has no link, so the original stays an open, overdue claim in the kundreskontra although the customer owes nothing
on it, and no door could say afterwards which invoice it credits: Kreditera creates a second credit note, and a payment
would book money that never came.

This writes exactly the kundreskontra side of an ordinary credit and nothing else: the credit note points at its original
and rests at 'sent' (where a credit note issued here rests), and the original moves to 'credited' through the same write the
issue step uses (mark_original_invoice_credited). The two then net in the kundreskontra as any credited pair does.

It never books. So it refuses every pair an ordinary credit would have booked a verifikat for
(credit_note_needs_journal_entry: faktureringsmetoden always, kontantmetoden once the original was paid or booked), a credit
note that carries a verifikat of its own, ROT/RUT documents (part of the claim is Skatteverket's) and an original with a
kundförlust decision (its reserve is released by a verifikat). Those need the entries first; they are not invented here.

It is the user's statement about two documents, so it also refuses what cannot be one credit of one invoice: another
customer, another currency or rate, a credit above the invoice's open amount, a credit note already linked, an original
already credited. A credit below the open amount (a partial credit) is refused too: the ordinary credit is always a full
one, and 'credited' on an invoice the customer still owes part of would take it out of every payment door.

One case is already in the books: under kontantmetoden a paid invoice whose credit was refunded, where the refund's
verifikat (often imported with the rest of the books at a system change) booked the credit too: Dr 30xx + 26xx / Cr 19xx,
the mirror of the payment that booked the sale (BFL 5 kap 2 § third paragraph: the books may wait until payment). Naming
that verifikat (journal_entry_id) links the pair to it instead of refusing: the credit note gets it as its own verifikat and
as its refund (one invoice_payments row, dated as the verifikat), so it reads booked and settled exactly as a credit note
issued and refunded here, and no issue or repair step books the reversal a second time. Nothing is booked. The verifikat
must be posted, not dated ahead of today, in the credit note's räkenskapsår, used by no other document, pay back the whole
credit from 19xx without touching kundfordringar, and do nothing but take back a sale (voucher_reverses_sale).

One rule for every door (v1 and the staged MCP tool, lib/operations/invoice-credit-link.ts). A dry run runs every check and
stops before the first write.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.booking_mode import credit_note_needs_journal_entry
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.entry_lines import fetch_lines_by_entry_ids
from api.bookkeeping.ledger_line_amount import document_currency
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.db_error import DatabaseError
from api.common.port_stub import PortStub
from api.companies.accounting_method import SettingsRead, check_accounting_method
from api.currency.currency_utils import is_kronor_currency
from api.events.bus import event_bus
from api.events.types import CreditNoteCreated, event
from api.invoices import invoice_payment_row, invoice_settlement_side, issue_credit_note
from api.invoices.invoice_settlement_side import AR_CREDIT_SIDE, BANK_DEBIT_SIDE, voucher_reverses_sale
from api.invoices.matchable_statuses import is_owed_invoice_status
from api.invoices.paid_events import paid_at_from_date
from api.invoices.payment_date import future_payment_date_refusal
from api.invoices.rows import select_one
from api.money import ORE_TOLERANCE, round_ore, sum_ore

_log = structlog.get_logger("invoice.credit-link")

# Where an unlinked credit note may rest: imported as settled, or issued.
_LINKABLE_CREDIT_NOTE_STATUSES: Final = ("credited", "sent")
# Where a credit note linked to its refund's verifikat may rest. A draft with a number: the provider import makes one of a
# credit note it shows neither as sent nor as booked, and the verifikat is the proof that it was issued. Not 'credited': the
# migration's settled credit note, which the provider netted into its original's paid amount, so no money went back on it.
_VOUCHER_LINKABLE_CREDIT_NOTE_STATUSES: Final = ("draft", "sent")
# Statuses that say a payment exists: the booking check names those.
_PAID_ORIGINAL_STATUSES: Final = ("paid", "partially_paid")
# What a refund's verifikat cannot be: never an affärshändelse of its own.
_NOT_A_REFUND_SOURCES: Final = ("opening_balance", "storno")

type CreditNoteNotLinkableReason = Literal["not_an_invoice", "not_negative", "status", "refunded"]
type OriginalNotOpenReason = Literal["same_document", "not_an_invoice", "is_credit_note", "status", "has_credit_note"]
type CreditLinkBookingReason = Literal["accrual_method", "original_paid_or_booked", "credit_note_booked", "rot_rut", "customer_loss_decision"]
type CreditLinkAmountReason = Literal["exceeds_open_amount", "partial_credit", "credit_cap"]
# Why the named verifikat cannot be the credit's: not_found, not_posted (cancelled, reversed, a storno or an ingående
# balans), future_date, other_fiscal_year (the credit note is dated in another räkenskapsår), accrual_method (only
# kontantmetoden books a credit at its refund), original_not_paid (nothing was paid, so nothing went back: link without a
# verifikat), foreign_currency, in_use (another document's payment or verifikat), not_a_refund (what left 19xx is not the
# credit amount, or it touches kundfordringar) and no_sale_reversal (it does more than take back a sale).
type CreditLinkVoucherReason = Literal[
  "not_found",
  "not_posted",
  "future_date",
  "other_fiscal_year",
  "accrual_method",
  "original_not_paid",
  "foreign_currency",
  "in_use",
  "not_a_refund",
  "no_sale_reversal",
]

type CreditLinkCode = Literal[
  "INVOICE_NOT_FOUND",
  "INVOICE_CREDIT_LINK_NOT_A_CREDIT_NOTE",
  "INVOICE_CREDIT_LINK_ALREADY_LINKED",
  "INVOICE_CREDIT_LINK_ORIGINAL_NOT_OPEN",
  "INVOICE_CREDIT_LINK_CUSTOMER_MISMATCH",
  "INVOICE_CREDIT_LINK_CURRENCY_MISMATCH",
  "INVOICE_CREDIT_LINK_BOOKING_REQUIRED",
  "INVOICE_CREDIT_LINK_VOUCHER_UNSUITABLE",
  "INVOICE_CREDIT_LINK_AMOUNT_MISMATCH",
  "INVOICE_CREDIT_LINK_RACE",
  "DB_ERROR",
]


@dataclass(frozen=True, slots=True)
class CreditRefundVoucher:
  """The verifikat that booked and refunded the credit. `voucher`: its reference as the books show it, "C7"."""

  id: str
  entry_date: str
  voucher: str


@dataclass(frozen=True, slots=True)
class CreditLinked:
  """The linked pair (or, for a dry run, the pair that would be). `credit_amount`: the credit note's amount, positive.
  `open_amount`: what the original still asked for before the link. `journal_entry`: the existing verifikat the credit was
  linked to, or None (the link books nothing and names none)."""

  dry_run: bool
  credit_note: dict[str, Any]
  original: dict[str, Any]
  credit_amount: Decimal
  open_amount: Decimal
  currency: str
  journal_entry: CreditRefundVoucher | None


@dataclass(frozen=True, slots=True)
class CreditLinkRefusal:
  """INVOICE_CREDIT_LINK_RACE: one of the two documents changed between the read and the write. `cause` ({message, code?})
  comes with DB_ERROR."""

  code: CreditLinkCode
  details: dict[str, Any] | None = None
  cause: dict[str, Any] | None = None


def _amount(value: Any) -> Decimal:
  return round_ore(value or 0)


def _db_failure(message: str, code: str | None = None) -> CreditLinkRefusal:
  return CreditLinkRefusal("DB_ERROR", cause={"message": message, "code": code})


def _db_error(error: DBAPIError | DatabaseError) -> CreditLinkRefusal:
  if isinstance(error, DatabaseError):
    return _db_failure(str(error), getattr(error, "code", None))
  return _db_failure(pg_error_message(error), pg_error_code(error))


def _not_a_credit_note(reason: CreditNoteNotLinkableReason, **details: Any) -> CreditLinkRefusal:
  return CreditLinkRefusal("INVOICE_CREDIT_LINK_NOT_A_CREDIT_NOTE", {"reason": reason, **details})


def _original_not_open(reason: OriginalNotOpenReason, **details: Any) -> CreditLinkRefusal:
  return CreditLinkRefusal("INVOICE_CREDIT_LINK_ORIGINAL_NOT_OPEN", {"reason": reason, **details})


def _booking_required(reason: CreditLinkBookingReason) -> CreditLinkRefusal:
  return CreditLinkRefusal("INVOICE_CREDIT_LINK_BOOKING_REQUIRED", {"reason": reason})


def _voucher_unsuitable(reason: CreditLinkVoucherReason) -> CreditLinkRefusal:
  return CreditLinkRefusal("INVOICE_CREDIT_LINK_VOUCHER_UNSUITABLE", {"reason": reason})


async def link_credit_note_to_invoice(
  session: AsyncSession,
  *,
  company_id: Any,
  user_id: Any,
  credit_note_id: str,
  invoice_id: str,
  journal_entry_id: str | None = None,
  dry_run: bool = False,
  log: Any = _log,
) -> CreditLinked | CreditLinkRefusal:
  """linkCreditNoteToInvoice. `journal_entry_id`: the existing verifikat that booked and refunded the credit
  (kontantmetoden, a paid original); without it the link books nothing and names no verifikat."""
  try:
    async with session.begin_nested():
      plan = await _plan_link(session, company_id, str(credit_note_id), str(invoice_id), str(journal_entry_id) if journal_entry_id else None)
  except (DBAPIError, DatabaseError) as error:
    return _db_error(error)
  if isinstance(plan, CreditLinkRefusal) or dry_run:
    return plan
  return await _write_link(session, company_id, user_id, plan, log)


async def _plan_link(
  session: AsyncSession, company_id: Any, credit_note_id: str, invoice_id: str, journal_entry_id: str | None
) -> CreditLinked | CreditLinkRefusal:
  """Every check, reading only: the pair as a dry run answers it, or the refusal."""
  read_invoice = "SELECT * FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)"
  company = str(company_id)
  credit_note = await select_one(session, read_invoice, {"i": credit_note_id, "c": company})
  original = await select_one(session, read_invoice, {"i": invoice_id, "c": company})
  if credit_note is None:
    return CreditLinkRefusal("INVOICE_NOT_FOUND", {"missing": "credit_note"})
  if original is None:
    return CreditLinkRefusal("INVOICE_NOT_FOUND", {"missing": "invoice"})
  if credit_note["id"] == original["id"]:
    return _original_not_open("same_document")

  refusal = _credit_note_refusal(credit_note, invoice_id, with_voucher=journal_entry_id is not None) or _pair_refusal(credit_note, original)
  if refusal:
    return refusal
  credit_total = _amount(credit_note["total"])
  currency = document_currency(credit_note["currency"])

  # What the original still asks for: the kundreskontra's own reading.
  original_total = _amount(original["total"])
  open_amount = round_ore(original_total - _amount(original["paid_amount"]))
  refusal = await _booking_refusal(session, company, credit_note, original, open_amount, currency, with_voucher=journal_entry_id is not None)
  if refusal:
    return refusal

  # An original that carries a credit note already has had its balance decided by that one (by the source system for an
  # imported pair): a second link cannot tell what is still open on it.
  siblings = (
    await session.execute(
      text("SELECT count(*) FROM invoices WHERE company_id = CAST(:c AS uuid) AND credited_invoice_id = CAST(:i AS uuid) AND status <> 'cancelled'"),
      {"c": company, "i": invoice_id},
    )
  ).scalar_one()
  if siblings:
    return _original_not_open("has_credit_note")

  # The credit is a full one: of what the customer still owes, or with a refund's verifikat, of what they paid (the whole
  # invoice).
  credit_amount = round_ore(-credit_total)
  credit_target = original_total if journal_entry_id else open_amount
  if credit_amount > credit_target + ORE_TOLERANCE:
    return _amount_mismatch("exceeds_open_amount", credit_amount, credit_target)
  if credit_amount < credit_target - ORE_TOLERANCE:
    return _amount_mismatch("partial_credit", credit_amount, credit_target)

  journal_entry = None
  if journal_entry_id:
    voucher = await _read_refund_voucher(session, company, journal_entry_id, invoice_id, credit_amount, str(credit_note["invoice_date"] or "")[:10])
    if isinstance(voucher, CreditLinkRefusal):
      return voucher
    journal_entry = voucher
  return CreditLinked(True, credit_note, original, credit_amount, open_amount, currency, journal_entry)


def _amount_mismatch(reason: CreditLinkAmountReason, credit_amount: Decimal, open_amount: Decimal) -> CreditLinkRefusal:
  return CreditLinkRefusal("INVOICE_CREDIT_LINK_AMOUNT_MISMATCH", {"reason": reason, "credit_amount": credit_amount, "open_amount": open_amount})


def _credit_note_refusal(credit_note: Mapping[str, Any], invoice_id: str, *, with_voucher: bool) -> CreditLinkRefusal | None:
  """The credit note: an issued kreditfaktura that credits nothing yet."""
  status = str(credit_note["status"] or "")
  if (credit_note["document_type"] or "invoice") != "invoice":
    return _not_a_credit_note("not_an_invoice")
  if credit_note["credited_invoice_id"]:
    linked_to = str(credit_note["credited_invoice_id"])
    return CreditLinkRefusal("INVOICE_CREDIT_LINK_ALREADY_LINKED", {"credited_invoice_id": linked_to, "same_invoice": linked_to == invoice_id})
  if _amount(credit_note["total"]) >= 0:
    return _not_a_credit_note("not_negative")
  # A draft leaves here issued, so it must carry its number already (ML 17 kap 24 §).
  unnumbered_draft = status == "draft" and not str(credit_note["invoice_number"] or "").strip()
  if status not in (_VOUCHER_LINKABLE_CREDIT_NOTE_STATUSES if with_voucher else _LINKABLE_CREDIT_NOTE_STATUSES) or unnumbered_draft:
    return _not_a_credit_note("status", status=status)
  if _amount(credit_note["paid_amount"]) != 0:
    # Money already went back to the customer on it: it is not open credit.
    return _not_a_credit_note("refunded")
  return None


def _pair_refusal(credit_note: Mapping[str, Any], original: Mapping[str, Any]) -> CreditLinkRefusal | None:
  """The original: an issued sales invoice, not credited before, of the same customer in the same currency."""
  status = str(original["status"] or "")
  if (original["document_type"] or "invoice") != "invoice":
    return _original_not_open("not_an_invoice")
  if is_credit_note_document(original):
    return _original_not_open("is_credit_note")
  if not is_owed_invoice_status(status) and status != "paid":
    return _original_not_open("status", status=status)
  if not credit_note["customer_id"] or credit_note["customer_id"] != original["customer_id"]:
    return CreditLinkRefusal("INVOICE_CREDIT_LINK_CUSTOMER_MISMATCH")
  # The same currency, and for a foreign one the same rate: only then do the two net in kronor.
  currency = document_currency(credit_note["currency"])
  if currency != document_currency(original["currency"]):
    return CreditLinkRefusal("INVOICE_CREDIT_LINK_CURRENCY_MISMATCH", {"reason": "currency"})
  if not is_kronor_currency(currency) and (credit_note["exchange_rate"] or 0) != (original["exchange_rate"] or 0):
    return CreditLinkRefusal("INVOICE_CREDIT_LINK_CURRENCY_MISMATCH", {"reason": "exchange_rate"})
  return None


async def _booking_refusal(
  session: AsyncSession,
  company_id: str,
  credit_note: Mapping[str, Any],
  original: Mapping[str, Any],
  open_amount: Decimal,
  currency: str,
  *,
  with_voucher: bool,
) -> CreditLinkRefusal | None:
  """Nothing is booked here, so nothing an ordinary credit would have booked."""
  settings = await select_one(session, "SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company_id})
  method = check_accounting_method(SettingsRead(data=settings))
  # Only kontantmetoden links without a booking. A method that cannot be read is not taken for it: the link is refused as it
  # is under faktureringsmetoden.
  if method.accounting_method is None or method.accounting_method == "accrual":
    return _voucher_unsuitable("accrual_method") if with_voucher else _booking_required("accrual_method")
  if with_voucher:
    # The verifikat pays back what the customer paid: the original is paid in full.
    if original["status"] != "paid" or abs(open_amount) > ORE_TOLERANCE:
      return _voucher_unsuitable("original_not_paid")
    if not is_kronor_currency(currency):
      return _voucher_unsuitable("foreign_currency")
  elif original["status"] in _PAID_ORIGINAL_STATUSES or credit_note_needs_journal_entry(method.accounting_method, original):
    return _booking_required("original_paid_or_booked")
  if credit_note["journal_entry_id"]:
    return _booking_required("credit_note_booked")
  if _amount(credit_note["deduction_total"]) != 0 or _amount(original["deduction_total"]) != 0:
    return _booking_required("rot_rut")
  decision = await select_one(
    session,
    "SELECT id FROM invoice_write_offs WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) LIMIT 1",
    {"c": company_id, "i": original["id"]},
  )
  return _booking_required("customer_loss_decision") if decision else None


async def _write_link(session: AsyncSession, company_id: Any, user_id: Any, pair: CreditLinked, log: Any) -> CreditLinked | CreditLinkRefusal:
  credit_note_id, invoice_id, voucher = str(pair.credit_note["id"]), str(pair.original["id"]), pair.journal_entry

  # 1. The credit note points at its original and rests where an issued credit note rests; with a refund's verifikat it also
  # carries that as its own and is settled by it, as one issued and refunded here is.
  try:
    linked = await _point_at_original(session, company_id, pair)
  except DBAPIError as error:
    # The schema's own verdict on the pair (enforce_credit_note_total_within_original).
    if pg_error_code(error) == "23514":
      return _amount_mismatch("credit_cap", pair.credit_amount, _amount(pair.original["total"]) if voucher else pair.open_amount)
    return _db_error(error)
  if linked is None:
    return CreditLinkRefusal("INVOICE_CREDIT_LINK_RACE")

  # 2. The refund's date and verifikat on the credit note, as the refund door records one (refund_credit_note): the
  # kontantmetod cut-off and every reskontra read as of a date read the rows.
  payment_row_id = None
  if voucher:
    recorded = await invoice_payment_row.record_invoice_payment_row(
      session,
      {
        "userId": str(user_id),
        "companyId": str(company_id),
        "invoice": {
          "id": credit_note_id,
          "currency": pair.credit_note["currency"],
          "exchange_rate": pair.credit_note["exchange_rate"],
          "paid_amount": 0,
        },
        "paymentDate": voucher.entry_date,
        "newPaidAmount": -pair.credit_amount,
        "journalEntryId": voucher.id,
        "source": "link",
        "linkBasis": {"basis": "user_confirmed"},
      },
    )
    if not recorded["ok"]:
      await _undo_link(session, company_id, pair, log)
      return _db_failure(recorded["error"], recorded.get("code"))
    payment_row_id = recorded["id"]

  # 3. The original moves to 'credited', by the write the issue step uses.
  moved, flip_error = await issue_credit_note.mark_original_invoice_credited(session, company_id, invoice_id)
  if not moved:
    # The original changed since it was read (paid, credited, cancelled). The link is undone only once the refund row is
    # gone: a row that survives keeps the credit note settled by it, so the two still agree and nothing reads the credit note
    # as unbooked (remove_invoice_payment_row logs the stranded row for an operator).
    if await invoice_payment_row.remove_invoice_payment_row(session, company_id, payment_row_id):
      await _undo_link(session, company_id, pair, log)
    return _db_failure(flip_error) if flip_error else CreditLinkRefusal("INVOICE_CREDIT_LINK_RACE")

  # The event log's record of who credited the invoice and when, and what the ordinary credit tells its listeners (a payment
  # link on the original is void). The link itself stands whatever a listener does.
  try:
    await event_bus.emit(event(CreditNoteCreated(credit_note=linked, company_id=str(company_id), user_id=str(user_id))), session=session)
  except PortStub:
    raise
  except Exception as error:
    log.warning("credit_note.created emit failed after a completed credit note link", error=repr(error))

  return CreditLinked(
    dry_run=False,
    credit_note=linked,
    original={**pair.original, "status": "credited", "remaining_amount": 0},
    credit_amount=pair.credit_amount,
    open_amount=pair.open_amount,
    currency=pair.currency,
    journal_entry=voucher,
  )


async def _point_at_original(session: AsyncSession, company_id: Any, pair: CreditLinked) -> dict[str, Any] | None:
  """Compare-and-set on what was read: a second link, a booking or a status change in between updates no row (None)."""
  voucher = pair.journal_entry
  settled = (
    ", journal_entry_id = CAST(:je AS uuid), paid_amount = CAST(:paid AS numeric), paid_at = CAST(CAST(:paid_at AS text) AS timestamptz)" if voucher else ""
  )
  params: dict[str, Any] = {
    "original": str(pair.original["id"]),
    "i": str(pair.credit_note["id"]),
    "c": str(company_id),
    "status": pair.credit_note["status"],
  }
  if voucher:
    params |= {"je": voucher.id, "paid": -pair.credit_amount, "paid_at": paid_at_from_date(voucher.entry_date)}
  async with session.begin_nested():
    return await select_one(
      session,
      f"""
        UPDATE invoices SET credited_invoice_id = CAST(:original AS uuid), status = 'sent'{settled}
         WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)
           AND credited_invoice_id IS NULL AND journal_entry_id IS NULL AND status = :status
        RETURNING *
      """,
      params,
    )


async def _undo_link(session: AsyncSession, company_id: Any, pair: CreditLinked, log: Any) -> None:
  """Put the credit note back as it was, so nothing half-linked remains."""
  before = pair.credit_note
  settled = (
    ", journal_entry_id = NULL, paid_amount = CAST(:paid AS numeric), paid_at = CAST(CAST(:paid_at AS text) AS timestamptz)" if pair.journal_entry else ""
  )
  params: dict[str, Any] = {"status": before["status"], "i": str(before["id"]), "c": str(company_id), "original": str(pair.original["id"])}
  if pair.journal_entry:
    params |= {"paid": _amount(before["paid_amount"]), "paid_at": before["paid_at"]}
  error: DBAPIError | None = None
  undone = None
  try:
    async with session.begin_nested():
      undone = await select_one(
        session,
        f"""
          UPDATE invoices SET credited_invoice_id = NULL, status = :status{settled}
           WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND credited_invoice_id = CAST(:original AS uuid)
          RETURNING id
        """,
        params,
      )
  except DBAPIError as e:
    error = e
  if undone is None:
    log.error("credit note link could not be undone", error=pg_error_message(error) if error else None, creditNoteId=params["i"], invoiceId=params["original"])


async def _read_refund_voucher(
  session: AsyncSession, company_id: str, journal_entry_id: str, original_id: str, credit_amount: Decimal, credit_note_date: str
) -> CreditRefundVoucher | CreditLinkRefusal:
  """The named verifikat, when it booked and refunded this credit: posted and live, used by no other document, its 19xx
  credits the whole credit with nothing on kundfordringar, and a debit that takes back a sale."""
  ids = {"je": journal_entry_id, "c": company_id}
  entry = await select_one(
    session,
    """
      SELECT id, status, source_type, entry_date, fiscal_period_id, voucher_series, voucher_number, reversed_by_id
        FROM journal_entries WHERE id = CAST(:je AS uuid) AND company_id = CAST(:c AS uuid)
    """,
    ids,
  )
  if entry is None:
    return _voucher_unsuitable("not_found")
  if entry["status"] != "posted" or entry["reversed_by_id"] or entry["source_type"] in _NOT_A_REFUND_SOURCES:
    return _voucher_unsuitable("not_posted")
  entry_date = str(entry["entry_date"])[:10]
  # A refund is a payment, never dated ahead of today (payment_date).
  if future_payment_date_refusal(entry_date):
    return _voucher_unsuitable("future_date")
  # The credit note and its refund in one räkenskapsår. Under kontantmetoden a credit still owed back on the year's last day
  # is booked there (BFL 5 kap 2 § third paragraph), and the year-end cut-off finds it only while the credit note has no
  # verifikat: linked to a refund of the next year, that skuld would never be booked.
  year = await select_one(
    session,
    "SELECT period_start, period_end FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)",
    {"p": entry["fiscal_period_id"], "c": company_id},
  )
  if year is None or not str(year["period_start"]) <= credit_note_date <= str(year["period_end"]):
    return _voucher_unsuitable("other_fiscal_year")

  lines = await fetch_lines_by_entry_ids(session, [journal_entry_id], "id, account_number, debit_amount, credit_amount")
  touches_receivable = any((line["account_number"] or "").startswith(AR_CREDIT_SIDE.account_prefix) for line in lines)
  # What left the liquid funds, net: a 19xx debit on the same verifikat is not refunded.
  refunded = sum_ore(
    (line["credit_amount"] or 0) - (line["debit_amount"] or 0) for line in lines if (line["account_number"] or "").startswith(BANK_DEBIT_SIDE.account_prefix)
  )
  if touches_receivable or abs(refunded - credit_amount) > ORE_TOLERANCE:
    return _voucher_unsuitable("not_a_refund")
  # Asked without the original's line accounts first: they can only turn a no into a yes.
  if not voucher_reverses_sale(lines, []) and not voucher_reverses_sale(
    lines, await invoice_settlement_side.invoice_line_posting_accounts(session, original_id)
  ):
    return _voucher_unsuitable("no_sale_reversal")

  # Used by no other document: a payment of an invoice or a supplier invoice, or an invoice's own verifikat.
  for table in ("invoice_payments", "supplier_invoice_payments", "invoices"):
    use = await select_one(session, f"SELECT id FROM {table} WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:je AS uuid) LIMIT 1", ids)
    if use:
      return _voucher_unsuitable("in_use")
  return CreditRefundVoucher(id=journal_entry_id, entry_date=entry_date, voucher=format_voucher(entry))
