# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/sale-first.ts (ported early by invoicing.delta.03): settling a customer invoice the books do not have
yet books its sale first.

Under faktureringsmetoden a kundfaktura is two affärshändelser: the sale, booked at fakturadatum (Dr 1510, and 1513 for a
ROT/RUT share / Cr 30xx + 26xx), and its payment (Dr the bank / Cr 1510). A company with
company_settings.defer_invoice_booking (#967, "Registrera men bokför inte") sends invoices without a verifikat and books
the sale later through the explicit Bokför step (book_invoice). A payment that reached such an invoice before Bokför used
to get the clearing alone: the revenue and the utgående moms never reached the ledger and 1510 kept a credit no sale ever
debited.

Every door that settles a customer invoice asks this module before it posts anything, in two steps:

- plan_sale_before_settlement: whether the sale must be booked first and, when it must, the Bokför step's dry run and
  what the sale leaves on kundfordringar. Writes nothing.
- book_sale_before_settlement: books it, right before the settlement posts.

A refusal of the Bokför step (a locked period, a partially paid invoice, a typed bookkeeping error) comes back with its
own code and details.sale_first, and the door refuses the payment with it: nothing is written, never a clearing without
its sale. Kontantmetoden is untouched (the cash entry books the whole sale at payment), and so is every company that books
at issue: there a missing link can be a sale that arrived through SIE or a provider migration, and booking it again would
double the revenue.

The TS's "never throws" holds for every error but a PortStub, which propagates (EXECUTOR §3).
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.booking_mode import invoice_booking_moment
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.common.port_stub import PortStub
from api.invoices.book_service import Outcome, book_invoice
from api.invoices.rows import select_one
from api.money import round_ore, to_double
from api.public_v1 import service as public_v1

_INVOICE_COLUMNS = "id, journal_entry_id, document_type, credited_invoice_id, total"

# Kundfordringar: 1510 and its sub-accounts, as the voucher matchers read them.
_RECEIVABLE_ACCOUNT_PREFIX = "151"


@dataclass(frozen=True, slots=True)
class SaleFirstContext:
  """The TS's OperationContext: whose books, and where a refusal is logged."""

  session: AsyncSession
  company_id: UUID | str
  user_id: UUID | str
  log: Any


@dataclass(frozen=True, slots=True)
class SaleFirstRefusal:
  """`code` is the Bokför step's or the settlement date's; `error` a typed bookkeeping error from the sale's entry
  builder, answered verbatim."""

  code: str
  details: dict[str, Any] | None = None
  error: BaseException | None = None
  ok: bool = False


@dataclass(frozen=True, slots=True)
class SaleFirstPlan:
  """`booked_since`: a concurrent Bokför booked the sale since the caller read the invoice, so the row's
  journal_entry_id is stale. `entry` is the sale verifikat Bokför will post, as its dry run builds it, and
  `receivable_sek` what it leaves on kundfordringar: what the settlement clears."""

  required: bool = False
  booked_since: bool = False
  invoice_id: str | None = None
  entry: Mapping[str, Any] | None = None
  receivable_sek: Decimal | None = None
  ok: bool = True


SALE_FIRST_NOT_REQUIRED = SaleFirstPlan(required=False)
"""The plan of a settlement that books no sale first."""


@dataclass(frozen=True, slots=True)
class SaleFirstBooking:
  """The sale verifikat: posted here (`booked_here`), by a concurrent Bokför, or None when none was required; and the
  Bokför step's non-blocking warnings."""

  journal_entry_id: str | None = None
  booked_here: bool = False
  warnings: list[dict[str, str]] = field(default_factory=list)
  ok: bool = True


def _lacks_own_verifikat(invoice: Mapping[str, Any] | None) -> bool:
  """A faktura with no verifikat of its own. A credit note, proforma, quote or delivery note is left to its own flow."""
  if not invoice or invoice.get("journal_entry_id") or is_credit_note_document(invoice):
    return False
  return not invoice.get("document_type") or invoice["document_type"] == "invoice"


def settlement_books_sale_first(settings: Mapping[str, Any] | None, invoice: Mapping[str, Any] | None) -> bool:
  """Whether settling this invoice must first book its sale: the company books customer invoices in a separate step
  (faktureringsmetoden with defer_invoice_booking) and the faktura has no verifikat of its own."""
  return _lacks_own_verifikat(invoice) and invoice_booking_moment(settings) == "manual"


def sale_receivable_sek(entry: Mapping[str, Any]) -> Decimal:
  """The SEK a sale verifikat leaves on kundfordringar: its debits less its credits on the accounts-receivable account.
  1513, Skatteverket's share, is another account and never the customer's to pay."""
  receivable_account = resolve_account_role(PINNED_JURISDICTION, "accounts_receivable")
  carried = 0.0
  for line in entry["lines"]:
    if line["account_number"] == receivable_account:
      carried += to_double(line.get("debit_amount") or 0) - to_double(line.get("credit_amount") or 0)
  return round_ore(carried)


def _refusal(invoice_id: str, code: str, details: Mapping[str, Any] | None = None, error: BaseException | None = None) -> SaleFirstRefusal:
  return SaleFirstRefusal(code=code, details={**(details or {}), "sale_first": True, "invoice_id": invoice_id}, error=error)


async def _read_booking_settings(ctx: SaleFirstContext) -> dict[str, Any] | None:
  async with ctx.session.begin_nested():
    return await select_one(
      ctx.session,
      "SELECT accounting_method, defer_invoice_booking FROM company_settings WHERE company_id = CAST(:c AS uuid)",
      {"c": str(ctx.company_id)},
    )


_PAYMENT_DATE_CODES = ("PERIOD_LOCKED", "INVOICE_PAID_NO_FISCAL_PERIOD")
# The codes match_batch_allocate answers for its own date.
_BATCH_DATE_CODES = ("BATCH_PERIOD_LOCKED", "BATCH_NO_FISCAL_PERIOD")


async def _settlement_date_refusal(
  ctx: SaleFirstContext, invoice_id: str, settlement_date: str, codes: tuple[str, str] = _PAYMENT_DATE_CODES
) -> SaleFirstRefusal | None:
  """The settlement date must take a verifikat before anything is booked: a locked or closed period, the company lock
  date, or no fiscal year refuses here, so the sale is never written for a payment that then cannot post."""
  locked_code, no_period_code = codes
  verdict = await public_v1.check_period_lock(ctx.session, ctx.company_id, settlement_date)
  if verdict.get("locked"):
    period = {"fiscal_period_id": verdict["fiscal_period_id"]} if verdict.get("fiscal_period_id") else {}
    return _refusal(invoice_id, locked_code, {"reason": verdict.get("reason"), **period, "payment_date": settlement_date})
  if verdict.get("reason") == "no_fiscal_period":
    return _refusal(invoice_id, no_period_code, {"payment_date": settlement_date})
  return None


async def plan_sale_before_settlement(
  ctx: SaleFirstContext, invoice: Mapping[str, Any], *, settlement_date: str | None = None
) -> SaleFirstPlan | SaleFirstRefusal:
  """Whether settling `invoice` must book its sale first and, when it must, the Bokför step's dry run. `settlement_date`
  is the date the payment verifikat will carry; omit it when the settlement posts none (a link to an existing
  verifikat). Writes nothing."""
  # Booked already, or not a faktura: no read needed.
  if not _lacks_own_verifikat(invoice):
    return SALE_FIRST_NOT_REQUIRED
  invoice_id = str(invoice["id"])
  try:
    # Fail closed: settling with guessed settings could skip the sale.
    if not settlement_books_sale_first(await _read_booking_settings(ctx), invoice):
      return SALE_FIRST_NOT_REQUIRED
    return await _plan_deferred(ctx, invoice_id, settlement_date)
  except PortStub:
    raise
  except Exception as err:
    ctx.log.error("sale-first: planning failed", error=repr(err), invoiceId=invoice_id)
    return _refusal(invoice_id, "INVOICE_BOOK_FAILED")


async def plan_sale_before_settlement_by_id(ctx: SaleFirstContext, invoice_id: str, *, settlement_date: str | None = None) -> SaleFirstPlan | SaleFirstRefusal:
  """plan_sale_before_settlement for a door that holds only the invoice's id (a link to an existing verifikat): the
  company setting is read first, and the invoice only when the company books in a separate step. A missing invoice needs
  nothing booked: the door refuses it on its own terms."""
  try:
    settings = await _read_booking_settings(ctx)
    if invoice_booking_moment(settings) != "manual":
      return SALE_FIRST_NOT_REQUIRED
    async with ctx.session.begin_nested():
      invoice = await select_one(
        ctx.session,
        f"SELECT {_INVOICE_COLUMNS} FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)",
        {"i": invoice_id, "c": str(ctx.company_id)},
      )
    if not settlement_books_sale_first(settings, invoice):
      return SALE_FIRST_NOT_REQUIRED
    return await _plan_deferred(ctx, invoice_id, settlement_date)
  except PortStub:
    raise
  except Exception as err:
    ctx.log.error("sale-first: planning failed", error=repr(err), invoiceId=invoice_id)
    return _refusal(invoice_id, "INVOICE_BOOK_FAILED")


async def _book(ctx: SaleFirstContext, invoice_id: str, *, dry_run: bool = False) -> Outcome:
  return await book_invoice(ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, log=ctx.log, invoice_id=invoice_id, dry_run=dry_run)


async def _plan_deferred(ctx: SaleFirstContext, invoice_id: str, settlement_date: str | None) -> SaleFirstPlan | SaleFirstRefusal:
  if settlement_date:
    date_refusal = await _settlement_date_refusal(ctx, invoice_id, settlement_date)
    if date_refusal:
      return date_refusal
  dry_run = await _book(ctx, invoice_id, dry_run=True)
  if not dry_run.ok:
    # Booked since the caller read it: the settlement clears that verifikat.
    if dry_run.code == "INVOICE_BOOK_ALREADY_BOOKED":
      return SaleFirstPlan(required=False, booked_since=True)
    return _refusal(invoice_id, dry_run.code or "INVOICE_BOOK_FAILED", dry_run.details, dry_run.error)
  if not dry_run.dry_run:
    return _refusal(invoice_id, "INVOICE_BOOK_FAILED")
  entry = dry_run.preview["journal_entry"]
  return SaleFirstPlan(required=True, invoice_id=invoice_id, entry=entry, receivable_sek=sale_receivable_sek(entry))


async def book_sale_before_settlement(ctx: SaleFirstContext, plan: SaleFirstPlan) -> SaleFirstBooking | SaleFirstRefusal:
  """Book the sale a plan requires, through the Bokför step. A door calls it after its own checks and right before it
  posts the settlement. A refusal (a concurrent change since the plan) writes nothing, except what Bokför itself cancels
  when another request claimed the invoice first."""
  if not plan.required or plan.invoice_id is None:
    return SaleFirstBooking(journal_entry_id=None)
  invoice_id = plan.invoice_id
  try:
    outcome = await _book(ctx, invoice_id)
    if outcome.ok:
      if outcome.dry_run:
        return _refusal(invoice_id, "INVOICE_BOOK_FAILED")
      return SaleFirstBooking(journal_entry_id=str(outcome.data["journal_entry_id"]), booked_here=True, warnings=outcome.warnings)
    if outcome.code in ("INVOICE_BOOK_ALREADY_BOOKED", "INVOICE_BOOK_CONFLICT"):
      # A concurrent Bokför (or another settlement that booked it first) linked the sale: settle against that verifikat.
      async with ctx.session.begin_nested():
        existing = (
          await ctx.session.execute(
            text("SELECT journal_entry_id FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)"),
            {"i": invoice_id, "c": str(ctx.company_id)},
          )
        ).scalar_one_or_none()
      if existing:
        return SaleFirstBooking(journal_entry_id=str(existing))
    ctx.log.warning("sale-first: the Bokför step refused the sale", invoiceId=invoice_id, code=outcome.code)
    return _refusal(invoice_id, outcome.code or "INVOICE_BOOK_FAILED", outcome.details, outcome.error)
  except PortStub:
    raise
  except Exception as err:
    ctx.log.error("sale-first: booking the sale failed", error=repr(err), invoiceId=invoice_id)
    return _refusal(invoice_id, "INVOICE_BOOK_FAILED")


@dataclass(frozen=True, slots=True)
class SaleFirstBatchPlan:
  """One required plan per customer invoice a samlingsbetalning settles."""

  plans: list[SaleFirstPlan] = field(default_factory=list)
  ok: bool = True


async def plan_sales_before_batch_settlement(
  ctx: SaleFirstContext, invoice_ids: Sequence[str], settlement_date: Callable[[], Awaitable[str | None]]
) -> SaleFirstBatchPlan | SaleFirstRefusal:
  """The batch form of plan_sale_before_settlement, for one bank row that settles several customer invoices
  (match_batch_allocate): one settings read, one read of the invoices, then the Bokför dry run of each that must be
  booked first. The first refusal refuses the batch; `settlement_date` is asked for only when a sale is required."""
  ids = list(dict.fromkeys(str(i) for i in invoice_ids))
  if not ids:
    return SaleFirstBatchPlan([])
  try:
    settings = await _read_booking_settings(ctx)
    # Only a deferring company has anything to book: no invoice read otherwise.
    if invoice_booking_moment(settings) != "manual":
      return SaleFirstBatchPlan([])
    async with ctx.session.begin_nested():
      rows = await ctx.session.execute(
        text(f"SELECT {_INVOICE_COLUMNS} FROM invoices WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)"),
        {"ids": ids, "c": str(ctx.company_id)},
      )
      unbooked = {str(row["id"]) for row in rows.mappings() if settlement_books_sale_first(settings, dict(row))}
    # In the caller's order, so the first refusal is the first invoice that has one.
    unbooked_ids = [i for i in ids if i in unbooked]
    if not unbooked_ids:
      return SaleFirstBatchPlan([])
    date = await settlement_date()
    if date:
      date_refusal = await _settlement_date_refusal(ctx, unbooked_ids[0], date, _BATCH_DATE_CODES)
      if date_refusal:
        return date_refusal
    plans: list[SaleFirstPlan] = []
    for invoice_id in unbooked_ids:
      plan = await _plan_deferred(ctx, invoice_id, None)
      if isinstance(plan, SaleFirstRefusal):
        return plan
      if plan.required:
        plans.append(plan)
    return SaleFirstBatchPlan(plans)
  except PortStub:
    raise
  except Exception as err:
    ctx.log.error("sale-first: batch planning failed", error=repr(err))
    return SaleFirstRefusal(code="INVOICE_BOOK_FAILED", details={"sale_first": True})


@dataclass(frozen=True, slots=True)
class SaleFirstBatchBooking:
  """Sale verifikat per invoice id, posted here or by a concurrent Bokför (`journal_entry_ids`), and the ones this call
  posted. With a `refusal`, `posted_journal_entry_ids` are the sales posted before it: each a correct booking of its
  invoice, which stands."""

  journal_entry_ids: dict[str, str] = field(default_factory=dict)
  posted_journal_entry_ids: dict[str, str] = field(default_factory=dict)
  warnings: list[dict[str, str]] = field(default_factory=list)
  refusal: SaleFirstRefusal | None = None

  @property
  def ok(self) -> bool:
    return self.refusal is None


async def book_sales_before_batch_settlement(ctx: SaleFirstContext, plans: Sequence[SaleFirstPlan]) -> SaleFirstBatchBooking:
  """Book every sale a batch plan requires, in order, right before the samlingsbetalning posts. Stops at the first
  refusal and names what it had posted by then."""
  result = SaleFirstBatchBooking({}, {}, [])
  for plan in plans:
    booked = await book_sale_before_settlement(ctx, plan)
    if isinstance(booked, SaleFirstRefusal):
      return SaleFirstBatchBooking({}, result.posted_journal_entry_ids, [], refusal=booked)
    if booked.journal_entry_id and plan.invoice_id:
      result.journal_entry_ids[plan.invoice_id] = booked.journal_entry_id
      if booked.booked_here:
        result.posted_journal_entry_ids[plan.invoice_id] = booked.journal_entry_id
    result.warnings.extend(booked.warnings)
  return result


def sale_first_preview(plan: SaleFirstPlan) -> dict[str, Any]:
  """What a preview or a staged approval shows of a plan: the sale verifikat the settlement books first, or nothing."""
  return {"books_sale_first": True, "sale_entry": plan.entry} if plan.required else {}


def clears_receivable(lines: Sequence[Mapping[str, Any]]) -> bool:
  """Whether a payment's lines clear the receivable (credit a 151x account). Only such a payment needs the sale booked
  first: lines that book the revenue themselves (a hand-made Dr 1930 / Cr 30xx) already carry the sale, and booking it
  again would double the revenue and the utgående moms."""
  return any(line["account_number"].startswith(_RECEIVABLE_ACCOUNT_PREFIX) and to_double(line.get("credit_amount") or 0) > 0 for line in lines)


def sale_first_refusal_code(refusal: SaleFirstRefusal) -> str:
  """A refusal's code as an agent or API reads it: a typed bookkeeping error answers with its own code."""
  code = getattr(refusal.error, "code", None)
  return code if isinstance(code, str) else refusal.code
