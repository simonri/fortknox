"""Settling a supplier invoice the books do not have yet books its registration first (port of
src/lib/supplier-invoices/registration-first.ts, in part: ported early by banking.delta.02 for the bank match of one
invoice and by banking.delta.14 for the samlingsbetalning's batch forms; planRegistrationBeforeSettlementById came with the
merge of port/invoicing, whose voucher link calls it).

Under faktureringsmetoden a leverantörsfaktura is two affärshändelser: the invoice, booked at fakturadatum (Dr cost +
ingående moms / Cr 2440), and its payment (Dr 2440 / Cr the bank). A company with defer_invoice_booking (#967) registers
the invoice without its verifikat and books it later through the explicit Bokför step (book_service.book_supplier_invoice).
A payment that arrives first would post the clearing alone: the cost and the ingående moms would never reach the ledger and
2440 would keep a debit no registration ever credited. So a door asks this module before it posts anything:

  plan_registration_before_settlement   whether the invoice must be booked first and, when it must, the Bokför step's own
    dry run, plus the lock on the settlement date. Writes nothing.
  book_registration_before_settlement   the Bokför step itself, once the door has run its own checks.

A refusal carries the Bokför step's own code (or its typed bookkeeping error) with details.registration_first, and the door
refuses the payment with it: never a clearing without its registration. Kontantmetoden is untouched (the cash entry books
the whole invoice at payment), and so is every company that books at registration: there a missing link can be a
registration that arrived through SIE or a provider migration, and booking it again would double the cost.

Results are dicts with the TS's keys, as the settlement doors read them. A PortStub is re-raised (501), never a refusal.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.accounts.ops import attempt, db_message
from api.bookkeeping.booking_mode import invoice_booking_moment
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.port_stub import PortStub
from api.money import round_ore, to_double
from api.public_v1 import service as public_v1
from api.supplier_invoices import book_service


def _lacks_registration(invoice: Mapping[str, Any] | None) -> bool:
  """A credit note is never booked through Bokför, so it is left to its own flow."""
  return bool(invoice) and not invoice.get("is_credit_note") and not invoice.get("registration_journal_entry_id")  # type: ignore[union-attr]


def settlement_books_registration_first(settings: Mapping[str, Any] | None, invoice: Mapping[str, Any] | None) -> bool:
  """settlementBooksRegistrationFirst: the company books supplier invoices in a separate step (faktureringsmetoden with
  defer_invoice_booking) and the invoice has no registration verifikat."""
  return _lacks_registration(invoice) and invoice_booking_moment(settings) == "manual"


def registration_payable_sek(entry: Mapping[str, Any]) -> Decimal:
  """registrationPayableSek: the SEK a registration verifikat leaves on leverantörsskulder, the one account the
  registration builder books the skuld on."""
  payable = resolve_account_role(PINNED_JURISDICTION, "accounts_payable")
  carried = 0.0
  for line in entry["lines"]:
    if line["account_number"] == payable:
      carried += to_double(line.get("credit_amount") or 0) - to_double(line.get("debit_amount") or 0)
  return round_ore(carried)


def _not_required() -> dict[str, Any]:
  return {"ok": True, "required": False}


def _refusal(invoice_id: str, code: str | None, details: Mapping[str, Any] | None = None, error: Any = None) -> dict[str, Any]:
  refused: dict[str, Any] = {
    "ok": False,
    "code": code or "SI_BOOK_FAILED",
    "details": {**(details or {}), "registration_first": True, "supplier_invoice_id": invoice_id},
  }
  if error is not None:
    refused["error"] = error
  return refused


# (locked, no fiscal period): the payment doors' codes, and the ones match_batch_allocate answers for its own date.
_PAYMENT_DATE_CODES = ("SI_PAID_PERIOD_LOCKED", "INVOICE_PAID_NO_FISCAL_PERIOD")
_BATCH_DATE_CODES = ("BATCH_PERIOD_LOCKED", "BATCH_NO_FISCAL_PERIOD")


async def _settlement_date_refusal(
  ctx: OperationContext, invoice_id: str, settlement_date: str, codes: tuple[str, str] = _PAYMENT_DATE_CODES
) -> dict[str, Any] | None:
  """The settlement date must take a verifikat before anything is booked, so the registration is never written for a
  payment that then cannot post."""
  verdict = await public_v1.check_period_lock(ctx.session, ctx.company_id, settlement_date)
  if verdict.get("locked"):
    details = {"reason": verdict.get("reason"), "payment_date": settlement_date}
    if verdict.get("fiscal_period_id"):
      details["fiscal_period_id"] = verdict["fiscal_period_id"]
    return _refusal(invoice_id, codes[0], details)
  if verdict.get("reason") == "no_fiscal_period":
    return _refusal(invoice_id, codes[1], {"payment_date": settlement_date})
  return None


_SETTINGS_SQL = "SELECT accounting_method, defer_invoice_booking FROM company_settings WHERE company_id = :c"


async def _plan_deferred(ctx: OperationContext, invoice_id: str) -> dict[str, Any]:
  dry_run = await book_service.book_supplier_invoice(ctx, invoice_id, dry_run=True)
  if not dry_run.ok:
    # Booked since the caller read it: the settlement clears that verifikat.
    if dry_run.code == "SI_BOOK_ALREADY_BOOKED":
      return _not_required()
    return _refusal(invoice_id, dry_run.code, dry_run.details, dry_run.error)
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


async def plan_registration_before_settlement(ctx: OperationContext, invoice: Mapping[str, Any], options: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """planRegistrationBeforeSettlement: whether settling `invoice` must book its registration first and, when it must, the
  Bokför step's dry run. `options.settlementDate` is the date the payment verifikat will carry; omit it when the settlement
  posts none. Writes nothing; a failure is a refusal.

  {ok: True, required: False} | {ok: True, required: True, supplierInvoiceId, entry, payableSek, createsAccrualSchedules}
  | {ok: False, code, details, error?}: `entry` is the verifikat Bokför will post, `payableSek` the skuld it leaves."""
  if not _lacks_registration(invoice):
    return _not_required()
  invoice_id = str(invoice["id"])
  try:
    settings = await attempt(ctx.session, _SETTINGS_SQL, {"c": ctx.company_id})
    if settings.error is not None:
      # Fail closed: settling with guessed settings could skip the registration.
      ctx.log.error("registration-first: company settings unreadable", error=db_message(settings.error), supplierInvoiceId=invoice_id)
      return _refusal(invoice_id, "SI_BOOK_FAILED")
    if not settlement_books_registration_first(settings.first, invoice):
      return _not_required()

    settlement_date = (options or {}).get("settlementDate")
    if settlement_date:
      refused = await _settlement_date_refusal(ctx, invoice_id, settlement_date)
      if refused is not None:
        return refused
    return await _plan_deferred(ctx, invoice_id)
  except PortStub:
    raise
  except Exception as err:
    ctx.log.exception("registration-first: planning failed", error=repr(err), supplierInvoiceId=invoice_id)
    return _refusal(invoice_id, "SI_BOOK_FAILED")


async def plan_registration_before_settlement_by_id(ctx: OperationContext, invoice_id: str, options: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """planRegistrationBeforeSettlementById: plan_registration_before_settlement for a door that holds only the invoice's id
  (a link to an existing verifikat). The company setting is read first, the invoice only when the company defers. A missing
  invoice needs nothing booked: the door refuses it on its own terms."""
  invoice_id = str(invoice_id)
  try:
    settings = await attempt(ctx.session, _SETTINGS_SQL, {"c": ctx.company_id})
    if settings.error is not None:
      ctx.log.error("registration-first: company settings unreadable", error=db_message(settings.error), supplierInvoiceId=invoice_id)
      return _refusal(invoice_id, "SI_BOOK_FAILED")
    if invoice_booking_moment(settings.first) != "manual":
      return _not_required()
    read = await attempt(
      ctx.session,
      "SELECT id, registration_journal_entry_id, is_credit_note FROM supplier_invoices WHERE id = CAST(:i AS uuid) AND company_id = :c",
      {"i": invoice_id, "c": ctx.company_id},
    )
    if read.error is not None:
      ctx.log.error("registration-first: supplier invoice unreadable", error=db_message(read.error), supplierInvoiceId=invoice_id)
      return _refusal(invoice_id, "SI_BOOK_FAILED")
    if not settlement_books_registration_first(settings.first, read.first):
      return _not_required()
    settlement_date = (options or {}).get("settlementDate")
    if settlement_date:
      refused = await _settlement_date_refusal(ctx, invoice_id, settlement_date)
      if refused is not None:
        return refused
    return await _plan_deferred(ctx, invoice_id)
  except PortStub:
    raise
  except Exception as err:
    ctx.log.exception("registration-first: planning failed", error=repr(err), supplierInvoiceId=invoice_id)
    return _refusal(invoice_id, "SI_BOOK_FAILED")


async def book_registration_before_settlement(ctx: OperationContext, plan: Mapping[str, Any]) -> dict[str, Any]:
  """bookRegistrationBeforeSettlement: book the registration a plan requires, through the Bokför step: after the door's own
  checks, right before it posts the settlement. A refusal (a concurrent change since the plan) writes nothing, except what
  Bokför itself cancels when another request claimed the invoice first.

  {ok: True, journalEntryId (None when none was required), bookedHere, warnings} or the refusal."""
  if not plan["required"]:
    return {"ok": True, "journalEntryId": None, "bookedHere": False, "warnings": []}
  invoice_id = str(plan["supplierInvoiceId"])
  try:
    outcome = await book_service.book_supplier_invoice(ctx, invoice_id)
    if outcome.ok:
      if outcome.dry_run:
        return _refusal(invoice_id, "SI_BOOK_FAILED")
      return {"ok": True, "journalEntryId": str(outcome.data["journal_entry_id"]), "bookedHere": True, "warnings": list(outcome.warnings or [])}
    if outcome.code == "SI_BOOK_ALREADY_BOOKED":
      # A concurrent Bokför (or another settlement) booked it: settle against that verifikat.
      row = await attempt(
        ctx.session,
        "SELECT registration_journal_entry_id FROM supplier_invoices WHERE id = CAST(:i AS uuid) AND company_id = :c",
        {"i": invoice_id, "c": ctx.company_id},
      )
      existing = (row.first or {}).get("registration_journal_entry_id")
      if existing:
        return {"ok": True, "journalEntryId": str(existing), "bookedHere": False, "warnings": []}
    ctx.log.warning("registration-first: the Bokför step refused the registration", supplierInvoiceId=invoice_id, code=outcome.code)
    return _refusal(invoice_id, outcome.code, outcome.details, outcome.error)
  except PortStub:
    raise
  except Exception as err:
    ctx.log.exception("registration-first: booking the registration failed", error=repr(err), supplierInvoiceId=invoice_id)
    return _refusal(invoice_id, "SI_BOOK_FAILED")


async def plan_registrations_before_batch_settlement(
  ctx: OperationContext, supplier_invoice_ids: Sequence[str], settlement_date: Callable[[], Awaitable[str | None]]
) -> dict[str, Any]:
  """planRegistrationsBeforeBatchSettlement: the registrations a samlingsbetalning must book first, in the caller's order,
  so the first refusal is the first invoice that has one: {ok: True, plans} or the refusal. `settlement_date` is read only
  when a registration is required; it must take the samlingsverifikation. Writes nothing."""
  ids = list(dict.fromkeys(str(invoice_id) for invoice_id in supplier_invoice_ids))
  if not ids:
    return {"ok": True, "plans": []}
  failed = {"ok": False, "code": "SI_BOOK_FAILED", "details": {"registration_first": True}}
  try:
    settings = await attempt(ctx.session, _SETTINGS_SQL, {"c": ctx.company_id})
    if settings.error is not None:
      ctx.log.error("registration-first: company settings unreadable", error=db_message(settings.error))
      return failed
    # Only a deferring company has anything to book: no invoice read otherwise.
    if invoice_booking_moment(settings.first) != "manual":
      return {"ok": True, "plans": []}
    invoices = await attempt(
      ctx.session,
      "SELECT id, registration_journal_entry_id, is_credit_note FROM supplier_invoices WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c",
      {"ids": ids, "c": ctx.company_id},
    )
    if invoices.error is not None:
      ctx.log.error("registration-first: supplier invoices unreadable", error=db_message(invoices.error))
      return failed
    required = {str(row["id"]) for row in invoices.rows if settlement_books_registration_first(settings.first, row)}
    unbooked = [invoice_id for invoice_id in ids if invoice_id in required]
    if not unbooked:
      return {"ok": True, "plans": []}
    date = await settlement_date()
    if date:
      refused = await _settlement_date_refusal(ctx, unbooked[0], date, _BATCH_DATE_CODES)
      if refused is not None:
        return refused
    plans = []
    for invoice_id in unbooked:
      plan = await _plan_deferred(ctx, invoice_id)
      if not plan["ok"]:
        return plan
      if plan["required"]:
        plans.append(plan)
    return {"ok": True, "plans": plans}
  except PortStub:
    raise
  except Exception as err:
    ctx.log.exception("registration-first: batch planning failed", error=repr(err))
    return failed


async def book_registrations_before_batch_settlement(ctx: OperationContext, plans: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """bookRegistrationsBeforeBatchSettlement: book every registration a batch plan requires, in order, right before the
  samlingsbetalning posts. {ok: True, journalEntryIds (posted here or by a concurrent Bokför), postedJournalEntryIds,
  warnings}, or the first refusal with the postedJournalEntryIds before it (each a correct booking that stays)."""
  journal_entry_ids: dict[str, str] = {}
  posted: dict[str, str] = {}
  warnings: list[dict[str, str]] = []
  for plan in plans:
    booked = await book_registration_before_settlement(ctx, plan)
    if not booked["ok"]:
      return {**booked, "postedJournalEntryIds": posted}
    if booked["journalEntryId"]:
      journal_entry_ids[str(plan["supplierInvoiceId"])] = booked["journalEntryId"]
      if booked["bookedHere"]:
        posted[str(plan["supplierInvoiceId"])] = booked["journalEntryId"]
    warnings.extend(booked["warnings"])
  return {"ok": True, "journalEntryIds": journal_entry_ids, "postedJournalEntryIds": posted, "warnings": warnings}
