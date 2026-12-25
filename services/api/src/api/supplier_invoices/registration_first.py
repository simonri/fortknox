"""Settling a supplier invoice the books do not have yet books its registration first (port of
src/lib/supplier-invoices/registration-first.ts).

Under faktureringsmetoden a leverantörsfaktura is two affärshändelser: the invoice, booked at fakturadatum (Debit cost +
ingående moms / Credit 2440 Leverantörsskulder), and its payment (Debit 2440 / Credit the bank). A company with
company_settings.defer_invoice_booking (#967, "Registrera men bokför inte") registers the invoice without its verifikat
and books it later through the explicit Bokför step (book_service.py). Clearing such an invoice alone would leave the cost
and the ingående moms out of the ledger and 2440 with a debit no registration ever credited, and Bokför would then refuse
the paid invoice.

Every door that settles a supplier invoice asks this module before it posts anything: mark-paid and its preview, the bank
match, the samlingsbetalning and the link to an existing verifikat. Payment files (betalfil) book nothing and settle
through these doors. Two steps:

  plan_registration_before_settlement   whether the invoice must be booked first and, when it must, the Bokför step's own
    dry run: every check it runs and the verifikat it would post. Also the lock on the settlement date, so the common
    refusal of the payment comes before the registration is written. Writes nothing.
  book_registration_before_settlement   the Bokför step itself, dated as Bokför dates it, once the door has run its own
    checks.

A refusal carries the Bokför step's own code (or its typed bookkeeping error) with details.registration_first, and the
door refuses the payment with it: never a clearing without its registration. Kontantmetoden is untouched (the cash entry
books the whole invoice at payment), and so is every company that books at registration: there a missing link can be a
registration that arrived through SIE or a provider migration, and booking it again would double the cost.

Plans and bookings are mappings with the TS's keys, which the settlement doors read. The Bokför step runs in a savepoint,
so one that raises leaves the request's transaction usable and nothing half written.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.accounts.ops import DbResult, attempt, db_message
from api.bookkeeping.booking_mode import invoice_booking_moment
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.money import from_double, round_ore, to_double
from api.public_v1 import service as public_v1
from api.supplier_invoices import book_service


class RegistrationFirstRefusal(TypedDict):
  ok: Literal[False]
  code: str
  """The Bokför step's code, or the settlement date's."""
  details: NotRequired[dict[str, Any]]
  error: NotRequired[BaseException]
  """A typed bookkeeping error from the registration builder, answered verbatim."""


class RegistrationNotRequired(TypedDict):
  ok: Literal[True]
  required: Literal[False]


class RequiredRegistration(TypedDict):
  ok: Literal[True]
  required: Literal[True]
  supplierInvoiceId: str
  entry: dict[str, Any]
  """The registration verifikat Bokför will post, as its dry run builds it."""
  payableSek: Decimal
  """SEK the registration leaves on leverantörsskulder: the skuld the settlement clears."""
  createsAccrualSchedules: bool


RegistrationFirstPlan = RegistrationNotRequired | RequiredRegistration


class RegistrationBooked(TypedDict):
  ok: Literal[True]
  journalEntryId: str | None
  """The registration verifikat: posted here, by a concurrent Bokför, or None when none was required."""
  bookedHere: bool
  warnings: list[dict[str, str]]
  """The Bokför step's non-blocking warnings (an accrual schedule that failed)."""


class RegistrationFirstBatchPlan(TypedDict):
  ok: Literal[True]
  plans: list[RequiredRegistration]


class RegistrationsBooked(TypedDict):
  ok: Literal[True]
  journalEntryIds: dict[str, str]
  """Registration verifikat per supplier invoice id, posted here or by a concurrent Bokför."""
  postedJournalEntryIds: dict[str, str]
  """The ones this call posted."""
  warnings: list[dict[str, str]]


class RegistrationsRefused(RegistrationFirstRefusal):
  postedJournalEntryIds: dict[str, str]
  """Registrations posted before the refusal: immutable, each a correct booking of its invoice."""


# A locked or closed period, the company lock date, or no fiscal year refuses with the code the payment doors use.
_PAYMENT_DATE_CODES = ("SI_PAID_PERIOD_LOCKED", "INVOICE_PAID_NO_FISCAL_PERIOD")
# The codes match_batch_allocate answers for its own date.
_BATCH_DATE_CODES = ("BATCH_PERIOD_LOCKED", "BATCH_NO_FISCAL_PERIOD")


def settlement_books_registration_first(settings: Mapping[str, Any] | None, invoice: Mapping[str, Any] | None) -> bool:
  """Whether settling this invoice must first book its registration: the company books supplier invoices in a separate
  step (faktureringsmetoden with defer_invoice_booking) and the invoice has no registration verifikat. A credit note is
  never booked through Bokför, so it is left to its own flow."""
  if not invoice or invoice.get("is_credit_note") or invoice.get("registration_journal_entry_id"):
    return False
  return invoice_booking_moment(settings) == "manual"


def registration_payable_sek(entry: Mapping[str, Any]) -> Decimal:
  """The SEK a registration verifikat leaves on leverantörsskulder: its credits less its debits on the accounts-payable
  account, the one account the registration builder books the skuld on."""
  payable_account = resolve_account_role(PINNED_JURISDICTION, "accounts_payable")
  carried = Decimal(0)
  for line in entry["lines"]:
    if line["account_number"] == payable_account:
      carried += _amount(line.get("credit_amount")) - _amount(line.get("debit_amount"))
  return round_ore(carried)


def _amount(value: Any) -> Decimal:
  return from_double(to_double(value or 0))


def _not_required() -> RegistrationNotRequired:
  return {"ok": True, "required": False}


def _refusal(invoice_id: str, code: str, details: Mapping[str, Any] | None = None, error: BaseException | None = None) -> RegistrationFirstRefusal:
  refused: RegistrationFirstRefusal = {
    "ok": False,
    "code": code,
    "details": {**(details or {}), "registration_first": True, "supplier_invoice_id": invoice_id},
  }
  if error is not None:
    refused["error"] = error
  return refused


def _batch_failed() -> RegistrationFirstRefusal:
  return {"ok": False, "code": "SI_BOOK_FAILED", "details": {"registration_first": True}}


async def _read_booking_settings(ctx: OperationContext) -> DbResult:
  return await attempt(
    ctx.session, "SELECT accounting_method, defer_invoice_booking FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(ctx.company_id)}
  )


async def _read_invoices(ctx: OperationContext, invoice_ids: Sequence[str]) -> DbResult:
  return await attempt(
    ctx.session,
    """
      SELECT id::text AS id, registration_journal_entry_id::text AS registration_journal_entry_id, is_credit_note
        FROM supplier_invoices WHERE id = ANY(CAST(CAST(:ids AS text[]) AS uuid[])) AND company_id = CAST(:c AS uuid)
    """,
    {"ids": list(invoice_ids), "c": str(ctx.company_id)},
  )


async def _bokfor(ctx: OperationContext, invoice_id: str, *, dry_run: bool) -> OperationOutcome:
  async with ctx.session.begin_nested():
    return await book_service.book_supplier_invoice(ctx, invoice_id, dry_run=dry_run)


async def _settlement_date_refusal(
  ctx: OperationContext, invoice_id: str, settlement_date: str, codes: tuple[str, str] = _PAYMENT_DATE_CODES
) -> RegistrationFirstRefusal | None:
  """The settlement date must take a verifikat before anything is booked, so the registration is never written for a
  payment that then cannot post."""
  locked_code, no_period_code = codes
  verdict = await public_v1.check_period_lock(ctx.session, ctx.company_id, settlement_date)
  if verdict["locked"]:
    details = {"reason": verdict.get("reason")}
    if verdict.get("fiscal_period_id"):
      details["fiscal_period_id"] = verdict["fiscal_period_id"]
    return _refusal(invoice_id, locked_code, {**details, "payment_date": settlement_date})
  if verdict.get("reason") == "no_fiscal_period":
    return _refusal(invoice_id, no_period_code, {"payment_date": settlement_date})
  return None


async def plan_registration_before_settlement(
  ctx: OperationContext, invoice: Mapping[str, Any], *, settlement_date: str | None = None
) -> RegistrationFirstPlan | RegistrationFirstRefusal:
  """Whether settling `invoice` must book its registration first and, when it must, the Bokför step's dry run.
  `settlement_date` is the date the payment verifikat will carry; omit it when the settlement posts none (a link to an
  existing verifikat). Writes nothing; never raises."""
  # Booked already, or a credit note: no read needed.
  if invoice.get("is_credit_note") or invoice.get("registration_journal_entry_id"):
    return _not_required()
  invoice_id = str(invoice["id"])
  try:
    read = await _read_booking_settings(ctx)
    # Fail closed: settling with guessed settings could skip the registration.
    if read.error is not None:
      ctx.log.error("registration-first: company settings unreadable", error=db_message(read.error), supplierInvoiceId=invoice_id)
      return _refusal(invoice_id, "SI_BOOK_FAILED")
    if not settlement_books_registration_first(read.first, invoice):
      return _not_required()
    return await _plan_deferred(ctx, invoice_id, settlement_date)
  except Exception as err:
    ctx.log.error("registration-first: planning failed", error=str(err), supplierInvoiceId=invoice_id)  # noqa: TRY400 -- the TS logged the error object
    return _refusal(invoice_id, "SI_BOOK_FAILED")


async def plan_registration_before_settlement_by_id(
  ctx: OperationContext, invoice_id: str, *, settlement_date: str | None = None
) -> RegistrationFirstPlan | RegistrationFirstRefusal:
  """plan_registration_before_settlement for a door that holds only the invoice's id (a link to an existing verifikat):
  the company setting is read first, and the invoice only when the company books in a separate step. A missing invoice
  needs nothing booked: the door refuses it on its own terms. Writes nothing; never raises."""
  try:
    read = await _read_booking_settings(ctx)
    if read.error is not None:
      ctx.log.error("registration-first: company settings unreadable", error=db_message(read.error), supplierInvoiceId=invoice_id)
      return _refusal(invoice_id, "SI_BOOK_FAILED")
    if invoice_booking_moment(read.first) != "manual":
      return _not_required()
    found = await _read_invoices(ctx, [invoice_id])
    if found.error is not None:
      ctx.log.error("registration-first: supplier invoice unreadable", error=db_message(found.error), supplierInvoiceId=invoice_id)
      return _refusal(invoice_id, "SI_BOOK_FAILED")
    if not settlement_books_registration_first(read.first, found.first):
      return _not_required()
    return await _plan_deferred(ctx, invoice_id, settlement_date)
  except Exception as err:
    ctx.log.error("registration-first: planning failed", error=str(err), supplierInvoiceId=invoice_id)  # noqa: TRY400 -- the TS logged the error object
    return _refusal(invoice_id, "SI_BOOK_FAILED")


async def _plan_deferred(ctx: OperationContext, invoice_id: str, settlement_date: str | None) -> RegistrationFirstPlan | RegistrationFirstRefusal:
  if settlement_date:
    date_refusal = await _settlement_date_refusal(ctx, invoice_id, settlement_date)
    if date_refusal is not None:
      return date_refusal
  dry_run = await _bokfor(ctx, invoice_id, dry_run=True)
  if not dry_run.ok:
    # Booked since the caller read it: the settlement clears that verifikat.
    if dry_run.code == "SI_BOOK_ALREADY_BOOKED":
      return _not_required()
    return _refusal(invoice_id, dry_run.code or "SI_BOOK_FAILED", dry_run.details, dry_run.error)
  if not dry_run.dry_run:
    return _refusal(invoice_id, "SI_BOOK_FAILED")
  entry = dry_run.preview["journal_entry"]
  return {
    "ok": True,
    "required": True,
    "supplierInvoiceId": invoice_id,
    "entry": entry,
    "payableSek": registration_payable_sek(entry),
    "createsAccrualSchedules": dry_run.preview.get("creates_accrual_schedules") is True,
  }


async def book_registration_before_settlement(ctx: OperationContext, plan: RegistrationFirstPlan) -> RegistrationBooked | RegistrationFirstRefusal:
  """Book the registration a plan requires, through the Bokför step. A door calls it after its own checks and right
  before it posts the settlement. A refusal (a concurrent change since the plan) writes nothing, except what Bokför itself
  cancels when another request claimed the invoice first. Never raises."""
  if not plan["required"]:
    return {"ok": True, "journalEntryId": None, "bookedHere": False, "warnings": []}
  invoice_id = plan["supplierInvoiceId"]
  try:
    outcome = await _bokfor(ctx, invoice_id, dry_run=False)
    if outcome.ok:
      if outcome.dry_run:
        return _refusal(invoice_id, "SI_BOOK_FAILED")
      return {"ok": True, "journalEntryId": outcome.data["journal_entry_id"], "bookedHere": True, "warnings": outcome.warnings}
    if outcome.code == "SI_BOOK_ALREADY_BOOKED":
      # A concurrent Bokför (or another settlement) booked it: settle against that verifikat.
      found = (await _read_invoices(ctx, [invoice_id])).first
      if found is not None and found["registration_journal_entry_id"]:
        return {"ok": True, "journalEntryId": found["registration_journal_entry_id"], "bookedHere": False, "warnings": []}
    ctx.log.warning("registration-first: the Bokför step refused the registration", supplierInvoiceId=invoice_id, code=outcome.code)
    return _refusal(invoice_id, outcome.code or "SI_BOOK_FAILED", outcome.details, outcome.error)
  except Exception as err:
    ctx.log.error("registration-first: booking the registration failed", error=str(err), supplierInvoiceId=invoice_id)  # noqa: TRY400 -- the TS logged the error object
    return _refusal(invoice_id, "SI_BOOK_FAILED")


async def plan_registrations_before_batch_settlement(
  ctx: OperationContext, supplier_invoice_ids: Sequence[str], *, settlement_date: Callable[[], Awaitable[str | None]]
) -> RegistrationFirstBatchPlan | RegistrationFirstRefusal:
  """The batch form of plan_registration_before_settlement, for one bank row that settles several supplier invoices
  (match_batch_allocate): one settings read, one read of the invoices, then the Bokför dry run of each that must be booked
  first. The first refusal refuses the batch; `settlement_date` is asked for only when a registration is required. Never
  raises."""
  ids = list(dict.fromkeys(supplier_invoice_ids))
  if not ids:
    return {"ok": True, "plans": []}
  try:
    read = await _read_booking_settings(ctx)
    if read.error is not None:
      ctx.log.error("registration-first: company settings unreadable", error=db_message(read.error))
      return _batch_failed()
    # Only a deferring company has anything to book: no invoice read otherwise.
    if invoice_booking_moment(read.first) != "manual":
      return {"ok": True, "plans": []}
    found = await _read_invoices(ctx, ids)
    if found.error is not None:
      ctx.log.error("registration-first: supplier invoices unreadable", error=db_message(found.error))
      return _batch_failed()
    unbooked = {row["id"] for row in found.rows if settlement_books_registration_first(read.first, row)}
    # In the caller's order, so the first refusal is the first invoice that has one.
    unbooked_ids = [id_ for id_ in ids if id_ in unbooked]
    if not unbooked_ids:
      return {"ok": True, "plans": []}
    day = await settlement_date()
    if day:
      date_refusal = await _settlement_date_refusal(ctx, unbooked_ids[0], day, _BATCH_DATE_CODES)
      if date_refusal is not None:
        return date_refusal
    plans: list[RequiredRegistration] = []
    for id_ in unbooked_ids:
      plan = await _plan_deferred(ctx, id_, None)
      if not plan["ok"]:
        return plan
      if plan["required"]:
        plans.append(plan)
    return {"ok": True, "plans": plans}
  except Exception as err:
    ctx.log.error("registration-first: batch planning failed", error=str(err))  # noqa: TRY400 -- the TS logged the error object
    return _batch_failed()


async def book_registrations_before_batch_settlement(
  ctx: OperationContext, plans: Sequence[RequiredRegistration]
) -> RegistrationsBooked | RegistrationsRefused:
  """Book every registration a batch plan requires, in order, right before the samlingsbetalning posts. Stops at the first
  refusal and names what it had posted by then. Never raises."""
  journal_entry_ids: dict[str, str] = {}
  posted_journal_entry_ids: dict[str, str] = {}
  warnings: list[dict[str, str]] = []
  for plan in plans:
    booked = await book_registration_before_settlement(ctx, plan)
    if not booked["ok"]:
      return {**booked, "postedJournalEntryIds": posted_journal_entry_ids}
    if booked["journalEntryId"]:
      journal_entry_ids[plan["supplierInvoiceId"]] = booked["journalEntryId"]
      if booked["bookedHere"]:
        posted_journal_entry_ids[plan["supplierInvoiceId"]] = booked["journalEntryId"]
    warnings.extend(booked["warnings"])
  return {"ok": True, "journalEntryIds": journal_entry_ids, "postedJournalEntryIds": posted_journal_entry_ids, "warnings": warnings}
