"""Settling a customer invoice the books do not have yet books its sale first (port of src/lib/invoices/sale-first.ts, in
part: ported early by banking.delta.02 for the bank match of one invoice, by banking.delta.14 for the link by id and the
samlingsbetalning's batch forms; saleFirstPreview is invoicing.api.26's).

Under faktureringsmetoden a kundfaktura is two affärshändelser: the sale, booked at fakturadatum (Dr 1510, and 1513 for a
ROT/RUT share / Cr 30xx + 26xx), and its payment (Dr the bank / Cr 1510). A company with defer_invoice_booking (#967)
sends invoices without a verifikat and books the sale later through the explicit Bokför step (book_service.book_invoice).
A payment that arrives first would post the clearing alone: the revenue and the utgående moms would never reach the ledger
and 1510 would keep a credit no sale ever debited. So a door asks this module before it posts anything:

  plan_sale_before_settlement   whether the invoice must be booked first and, when it must, the Bokför step's own dry
    run, plus the lock on the settlement date. Writes nothing.
  book_sale_before_settlement   the Bokför step itself, once the door has run its own checks.

A refusal carries the Bokför step's own code (or its typed bookkeeping error) with details.sale_first, and the door refuses
the payment with it. Kontantmetoden is untouched (the cash entry books the whole sale at payment), and so is every company
that books at issue: there a missing link can be a sale that arrived through SIE, and booking it again would double the
revenue.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.booking_mode import invoice_booking_moment
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.common.port_stub import PortStub
from api.invoices import book_service
from api.money import round_ore, to_double
from api.public_v1 import service as public_v1


@dataclass(frozen=True, slots=True)
class SaleFirstRefusal:
  """`code` is the Bokför step's, or the settlement date's; `error` a typed bookkeeping error, answered verbatim."""

  code: str
  details: dict[str, Any]
  error: Any = None
  ok: Literal[False] = False


@dataclass(frozen=True, slots=True)
class SaleFirstPlan:
  """`booked_since`: a concurrent Bokför booked the sale since the caller read the invoice. `entry` is the sale verifikat
  Bokför will post (its dry run's), `receivable_sek` what it leaves on kundfordringar: what the settlement clears."""

  required: bool = False
  booked_since: bool = False
  invoice_id: str = ""
  entry: dict[str, Any] = field(default_factory=dict)
  receivable_sek: Decimal = Decimal(0)
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class SaleFirstBooking:
  """The sale verifikat, posted here or by a concurrent Bokför (None when none was required)."""

  journal_entry_id: str | None = None
  booked_here: bool = False
  warnings: list[dict[str, str]] = field(default_factory=list)
  ok: Literal[True] = True


SALE_FIRST_NOT_REQUIRED = SaleFirstPlan()


@dataclass(frozen=True, slots=True)
class SaleFirstBatchPlan:
  """The sales a batch must book first, in the caller's order."""

  plans: list[SaleFirstPlan] = field(default_factory=list)
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class SaleFirstBatchBooking:
  """The sale verifikat per invoice id: `journal_entry_ids` posted here or by a concurrent Bokför, `posted_journal_entry_ids`
  the ones this call posted (each a correct booking that stays). `refusal` is the first one refused, None when all are booked."""

  journal_entry_ids: dict[str, str] = field(default_factory=dict)
  posted_journal_entry_ids: dict[str, str] = field(default_factory=dict)
  warnings: list[dict[str, str]] = field(default_factory=list)
  refusal: SaleFirstRefusal | None = None


# (locked, no fiscal period): the payment doors' codes, and the ones match_batch_allocate answers for its own date.
_PAYMENT_DATE_CODES = ("PERIOD_LOCKED", "INVOICE_PAID_NO_FISCAL_PERIOD")
_BATCH_DATE_CODES = ("BATCH_PERIOD_LOCKED", "BATCH_NO_FISCAL_PERIOD")


def _lacks_own_verifikat(invoice: Mapping[str, Any] | None) -> bool:
  """A faktura with no verifikat of its own. Only a faktura carries a sale: a credit note, proforma, quote or delivery note
  is left to its own flow."""
  if not invoice or invoice.get("journal_entry_id") or is_credit_note_document(invoice):
    return False
  return (invoice.get("document_type") or "invoice") == "invoice"


def settlement_books_sale_first(settings: Mapping[str, Any] | None, invoice: Mapping[str, Any] | None) -> bool:
  """Whether settling this invoice must first book its sale: the company books customer invoices in a separate step and the
  faktura has no verifikat of its own."""
  return _lacks_own_verifikat(invoice) and invoice_booking_moment(settings) == "manual"


def sale_receivable_sek(entry: Mapping[str, Any]) -> Decimal:
  """The SEK a sale verifikat leaves on kundfordringar. 1513, Skatteverket's share, is another account."""
  receivable = resolve_account_role(PINNED_JURISDICTION, "accounts_receivable")
  carried = 0.0
  for line in entry["lines"]:
    if line["account_number"] == receivable:
      carried += to_double(line.get("debit_amount") or 0) - to_double(line.get("credit_amount") or 0)
  return round_ore(carried)


def _refusal(invoice_id: str, code: str, details: Mapping[str, Any] | None = None, error: Any = None) -> SaleFirstRefusal:
  return SaleFirstRefusal(code=code, details={**(details or {}), "sale_first": True, "invoice_id": invoice_id}, error=error)


async def _settlement_date_refusal(
  session: AsyncSession, company_id: UUID | str, invoice_id: str, settlement_date: str, codes: tuple[str, str] = _PAYMENT_DATE_CODES
) -> SaleFirstRefusal | None:
  """The settlement date must take a verifikat before anything is booked, so the sale is never written for a payment that
  then cannot post."""
  verdict = await public_v1.check_period_lock(session, company_id, settlement_date)
  if verdict.get("locked"):
    details = {"reason": verdict.get("reason"), "payment_date": settlement_date}
    if verdict.get("fiscal_period_id"):
      details["fiscal_period_id"] = verdict["fiscal_period_id"]
    return _refusal(invoice_id, codes[0], details)
  if verdict.get("reason") == "no_fiscal_period":
    return _refusal(invoice_id, codes[1], {"payment_date": settlement_date})
  return None


async def _read_booking_settings(session: AsyncSession, company_id: UUID | str) -> Mapping[str, Any] | None:
  async with session.begin_nested():
    return (
      (await session.execute(text("SELECT accounting_method, defer_invoice_booking FROM company_settings WHERE company_id = :c"), {"c": company_id}))
      .mappings()
      .one_or_none()
    )


async def _read_sale_first_invoices(session: AsyncSession, company_id: UUID | str, invoice_ids: Sequence[str]) -> list[dict[str, Any]]:
  async with session.begin_nested():
    rows = await session.execute(
      text("""
        SELECT id, journal_entry_id, document_type, credited_invoice_id, total FROM invoices
        WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c
      """),
      {"ids": list(invoice_ids), "c": company_id},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _plan_deferred(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, log: Any, invoice_id: str, settlement_date: str | None
) -> SaleFirstPlan | SaleFirstRefusal:
  if settlement_date:
    refused = await _settlement_date_refusal(session, company_id, invoice_id, settlement_date)
    if refused is not None:
      return refused
  dry_run = await book_service.book_invoice(session, company_id=company_id, user_id=user_id, log=log, invoice_id=invoice_id, dry_run=True)
  if not dry_run.ok:
    # Booked since the caller read it: the settlement clears that verifikat.
    if dry_run.code == "INVOICE_BOOK_ALREADY_BOOKED":
      return SaleFirstPlan(booked_since=True)
    return _refusal(invoice_id, dry_run.code or "INVOICE_BOOK_FAILED", dry_run.details, dry_run.error)
  if not dry_run.dry_run:
    return _refusal(invoice_id, "INVOICE_BOOK_FAILED")
  entry = dry_run.preview["journal_entry"]  # type: ignore[index]
  return SaleFirstPlan(required=True, invoice_id=invoice_id, entry=entry, receivable_sek=sale_receivable_sek(entry))


async def plan_sale_before_settlement(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, log: Any, invoice: Mapping[str, Any], settlement_date: str | None = None
) -> SaleFirstPlan | SaleFirstRefusal:
  """Whether settling `invoice` must book its sale first and, when it must, the Bokför step's dry run. `settlement_date` is
  the date the payment verifikat will carry; None when the settlement posts none. Writes nothing; a failure is a refusal."""
  if not _lacks_own_verifikat(invoice):
    return SALE_FIRST_NOT_REQUIRED
  invoice_id = str(invoice["id"])
  try:
    try:
      settings = await _read_booking_settings(session, company_id)
    except DBAPIError as err:
      # Fail closed: settling with guessed settings could skip the sale.
      log.error("sale-first: company settings unreadable", error=repr(err.orig), invoiceId=invoice_id)  # noqa: TRY400
      return _refusal(invoice_id, "INVOICE_BOOK_FAILED")
    if not settlement_books_sale_first(settings, invoice):
      return SALE_FIRST_NOT_REQUIRED
    return await _plan_deferred(session, company_id, user_id, log, invoice_id, settlement_date)
  except PortStub:
    raise
  except Exception as err:
    log.exception("sale-first: planning failed", error=repr(err), invoiceId=invoice_id)
    return _refusal(invoice_id, "INVOICE_BOOK_FAILED")


async def plan_sale_before_settlement_by_id(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, log: Any, invoice_id: str, settlement_date: str | None = None
) -> SaleFirstPlan | SaleFirstRefusal:
  """planSaleBeforeSettlementById: plan_sale_before_settlement for a door that holds only the invoice's id."""
  try:
    try:
      settings = await _read_booking_settings(session, company_id)
      if invoice_booking_moment(settings) != "manual":
        return SALE_FIRST_NOT_REQUIRED
      rows = await _read_sale_first_invoices(session, company_id, [invoice_id])
    except DBAPIError as err:
      log.error("sale-first: company settings or invoice unreadable", error=repr(err.orig), invoiceId=invoice_id)  # noqa: TRY400
      return _refusal(invoice_id, "INVOICE_BOOK_FAILED")
    if not settlement_books_sale_first(settings, rows[0] if rows else None):
      return SALE_FIRST_NOT_REQUIRED
    return await _plan_deferred(session, company_id, user_id, log, invoice_id, settlement_date)
  except PortStub:
    raise
  except Exception as err:
    log.exception("sale-first: planning failed", error=repr(err), invoiceId=invoice_id)
    return _refusal(invoice_id, "INVOICE_BOOK_FAILED")


async def plan_sales_before_batch_settlement(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  log: Any,
  invoice_ids: Sequence[str],
  settlement_date: Callable[[], Awaitable[str | None]],
) -> SaleFirstBatchPlan | SaleFirstRefusal:
  """planSalesBeforeBatchSettlement: the sales a samlingsbetalning must book first, in the caller's order, so the first
  refusal is the first invoice that has one. `settlement_date` is read only when a sale is required; it must take the
  samlingsverifikation. Writes nothing; a failure is a refusal."""
  ids = list(dict.fromkeys(str(invoice_id) for invoice_id in invoice_ids))
  if not ids:
    return SaleFirstBatchPlan()
  failed = SaleFirstRefusal(code="INVOICE_BOOK_FAILED", details={"sale_first": True})
  try:
    try:
      settings = await _read_booking_settings(session, company_id)
      # Only a deferring company has anything to book: no invoice read otherwise.
      if invoice_booking_moment(settings) != "manual":
        return SaleFirstBatchPlan()
      rows = await _read_sale_first_invoices(session, company_id, ids)
    except DBAPIError as err:
      log.error("sale-first: company settings or invoices unreadable", error=repr(err.orig))  # noqa: TRY400
      return failed
    required = {str(row["id"]) for row in rows if settlement_books_sale_first(settings, row)}
    unbooked = [invoice_id for invoice_id in ids if invoice_id in required]
    if not unbooked:
      return SaleFirstBatchPlan()
    date = await settlement_date()
    if date:
      refused = await _settlement_date_refusal(session, company_id, unbooked[0], date, _BATCH_DATE_CODES)
      if refused is not None:
        return refused
    plans: list[SaleFirstPlan] = []
    for invoice_id in unbooked:
      plan = await _plan_deferred(session, company_id, user_id, log, invoice_id, None)
      if not plan.ok:
        return plan
      if plan.required:
        plans.append(plan)
    return SaleFirstBatchPlan(plans)
  except PortStub:
    raise
  except Exception as err:
    log.exception("sale-first: batch planning failed", error=repr(err))
    return failed


async def book_sale_before_settlement(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, log: Any, plan: SaleFirstPlan
) -> SaleFirstBooking | SaleFirstRefusal:
  """Book the sale a plan requires, through the Bokför step: after the door's own checks, right before it posts the
  settlement. A refusal (a concurrent change since the plan) writes nothing, except what Bokför itself cancels when another
  request claimed the invoice first."""
  if not plan.required:
    return SaleFirstBooking()
  invoice_id = plan.invoice_id
  try:
    outcome = await book_service.book_invoice(session, company_id=company_id, user_id=user_id, log=log, invoice_id=invoice_id)
    if outcome.ok:
      if outcome.dry_run:
        return _refusal(invoice_id, "INVOICE_BOOK_FAILED")
      return SaleFirstBooking(journal_entry_id=str(outcome.data["journal_entry_id"]), booked_here=True, warnings=list(outcome.warnings or []))
    if outcome.code in ("INVOICE_BOOK_ALREADY_BOOKED", "INVOICE_BOOK_CONFLICT"):
      # A concurrent Bokför linked the sale: settle against that verifikat.
      existing = await session.scalar(
        text("SELECT journal_entry_id FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = :c"), {"i": invoice_id, "c": company_id}
      )
      if existing:
        return SaleFirstBooking(journal_entry_id=str(existing))
    log.warning("sale-first: the Bokför step refused the sale", invoiceId=invoice_id, code=outcome.code)
    return _refusal(invoice_id, outcome.code or "INVOICE_BOOK_FAILED", outcome.details, outcome.error)
  except PortStub:
    raise
  except Exception as err:
    log.exception("sale-first: booking the sale failed", error=repr(err), invoiceId=invoice_id)
    return _refusal(invoice_id, "INVOICE_BOOK_FAILED")


async def book_sales_before_batch_settlement(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, log: Any, plans: Sequence[SaleFirstPlan]
) -> SaleFirstBatchBooking:
  """bookSalesBeforeBatchSettlement: book every sale a batch plan requires, in order, right before the samlingsbetalning
  posts. Stops at the first refusal and names what it had posted by then."""
  outcome = SaleFirstBatchBooking()
  for plan in plans:
    booked = await book_sale_before_settlement(session, company_id, user_id, log, plan)
    if not booked.ok:
      return replace(outcome, refusal=booked)
    if booked.journal_entry_id:
      outcome.journal_entry_ids[plan.invoice_id] = booked.journal_entry_id
      if booked.booked_here:
        outcome.posted_journal_entry_ids[plan.invoice_id] = booked.journal_entry_id
    outcome.warnings.extend(booked.warnings)
  return outcome


# Kundfordringar: 1510 and its sub-accounts, as the voucher matchers read them.
_RECEIVABLE_ACCOUNT_PREFIX = "151"


def clears_receivable(lines: Sequence[Mapping[str, Any]]) -> bool:
  """Whether a payment's lines credit a 151x account. Only such a payment needs the sale booked first: lines that book the
  revenue themselves already carry the sale, and booking it again would double the revenue and the utgående moms."""
  return any(line["account_number"].startswith(_RECEIVABLE_ACCOUNT_PREFIX) and to_double(line.get("credit_amount") or 0) > 0 for line in lines)


def sale_first_refusal_code(refusal: SaleFirstRefusal) -> str:
  """A refusal's code as an agent or API reads it: a typed bookkeeping error answers with its own code."""
  code = getattr(refusal.error, "code", None)
  return code if isinstance(code, str) else refusal.code
