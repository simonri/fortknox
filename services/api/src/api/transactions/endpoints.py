"""Bank transaction routes (ports of src/app/api/transactions/[id]/**, banking.api.01):

  PATCH  /transactions/{id}/cash-account     move an unbooked row to another of the company's cash accounts
  POST   /transactions/{id}/attach-document  pin an underlag to a transaction (propagated at once when booked)
  DELETE /transactions/{id}/attach-document  take the pinned underlag off again (refused once on a verifikat)
  POST  /transactions/{id}/book             book a transaction on explicit lines (the booking dialog)
  POST  /transactions/{id}/categorize       categorize: business/private, a category or template, invoice match

Success shapes and failure envelopes are those of the TS routes.
"""

import contextlib
from typing import Any

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.agent.service import duplicate_check, passed
from api.agent.suggestion_log import record as suggestion_log
from api.bookkeeping import posting_port
from api.bookkeeping.bank_line_business_events import bank_line_booking_business_event, bank_line_storno_business_event
from api.bookkeeping.cancel_orphaned_entry import reverse_orphaned_journal_entry
from api.bookkeeping.cash_account_busy import is_cash_account_busy, retry_while_cash_account_busy
from api.bookkeeping.cash_account_voucher_series import resolve_cash_account_voucher_series
from api.bookkeeping.import_vat_base import refuse_import_vat_without_base
from api.bookkeeping.invoice_entries import bank_booking_context, books_bank_line_in_bank_direction, books_foreign_amount_as_kronor
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import AccountsNotInChartError, accounts_not_in_chart_response, bookkeeping_error_response
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.bookkeeping.voucher_warnings_guard import record_voucher_warnings_acknowledged, run_voucher_warnings_guard
from api.cash_accounts import service as cash_accounts
from api.cash_accounts.manage import CashAccountOperationContext
from api.common.api_schemas.banking import BookTransactionSchema, DashboardCategorizeSchema, MoveTransactionCashAccountSchema
from api.common.api_schemas.salary import AttachDocumentSchema
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.format import format_currency
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.events.bus import event_bus
from api.events.types import TransactionCategorized, event
from api.invoices.service import OperationOutcome
from api.money import to_double
from api.onboarding import service as onboarding
from api.reconciliation import voucher_bank_link
from api.transactions import (
  booking_duplicate,
  booking_duplicate_guard,
  categorize_core,
  document_attach,
  filed_vat_categorize,
  inbox_underlag,
  is_booked,
  manage,
)

router = APIRouter(tags=["transactions"])


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


def _op_ctx(ctx: RouteContext) -> CashAccountOperationContext:
  return CashAccountOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


@router.patch("/transactions/{transaction_id}/cash-account", summary="Move a transaction to another cash account", response_model=None)
@with_route_context("transaction.moveCashAccount", require_write=True)
async def move_transaction_cash_account(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Move an unbooked bank transaction to another of the company's cash accounts (addressed by its BAS 19xx ledger
  account): the escape hatch for rows that ingested under the wrong account or none. Only a mutable staging row may
  move: not booked, not confirmed-matched, not anchored through transaction_voucher_links; same currency; a disabled
  unused target is turned back on first (api.transactions.manage, shared with the v1 operation)."""
  blocked = await onboarding.guard_sandbox(ctx.session, ctx.company_id)
  if blocked:
    return blocked
  try:
    body = await validate_body(request, MoveTransactionCashAccountSchema, log=ctx.log, operation="transaction.moveCashAccount")
  except ValidationFailed as failed:
    return failed.response
  outcome = await manage.update_transaction(_op_ctx(ctx), transaction_id, {"account_number": body.account_number})
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": {"id": outcome.data["id"], "cash_account_id": outcome.data["cash_account_id"]}})


def _answer(outcome: OperationOutcome, ctx: RouteContext) -> Response | None:
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return None


@router.post("/transactions/{transaction_id}/attach-document", summary="Attach a document to a transaction", response_model=None)
@with_route_context("transaction.attach_document", require_write=True)
async def attach_document(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Pin an unmatched document_attachments row to a bank transaction, before or after it is categorized; on a
  booked transaction the link propagates to the verifikat at once. Idempotent: overwrites any existing link unless
  that one is already räkenskapsinformation; on the row's own verifikat the new document is then added beside it as one
  more underlag (api.transactions.document_attach, shared with v1 and MCP)."""
  try:
    body = await validate_body(request, AttachDocumentSchema)
  except ValidationFailed as failed:
    return failed.response
  outcome = await document_attach.attach_document_to_transaction(_op_ctx(ctx), transaction_id, str(body.document_id))
  return _answer(outcome, ctx) or _json({"data": outcome.data})


@router.delete("/transactions/{transaction_id}/attach-document", summary="Detach the document from a transaction", response_model=None)
@with_route_context("transaction.detach_document", require_write=True)
async def detach_document(ctx: RouteContext, transaction_id: str) -> Response:
  """Detach the document, releasing the inbox back-link first so the next booking does not re-anchor it. Blocked
  once the document has propagated into a journal entry (BFL 5 kap 6 §): only a storno undoes it then."""
  outcome = await document_attach.detach_document_from_transaction(_op_ctx(ctx), transaction_id)
  return _answer(outcome, ctx) or _json({"data": {"transaction_id": outcome.data["transaction_id"], "document_id": None}})


async def _transaction_row(ctx: RouteContext, transaction_id: str) -> dict[str, Any] | None:
  """`select('*').eq('id').eq('company_id').single()` as PostgREST's JSON row; None on any error or no row."""
  try:
    async with ctx.session.begin_nested():
      row = (
        (
          await ctx.session.execute(
            text("SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": transaction_id, "c": ctx.company_id}
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    return None
  return pg_row(row) if row else None


async def _link_transaction(
  ctx: RouteContext, transaction_id: str, values: dict[str, Any], expected_pointer: str | None
) -> tuple[list[dict[str, Any]] | None, DBAPIError | None]:
  """The CAS UPDATE on the pointer value read before booking (NULL, or a stale pointer at a reversed verifikat)."""
  sets = ", ".join(f"{k} = :v_{k}" for k in values)
  pointer = "journal_entry_id = CAST(:expected AS uuid)" if expected_pointer else "journal_entry_id IS NULL"
  params = {f"v_{k}": v for k, v in values.items()} | {"id": transaction_id, "c": ctx.company_id, "expected": expected_pointer}
  try:
    async with ctx.session.begin_nested():
      rows = (
        (await ctx.session.execute(text(f"UPDATE transactions SET {sets} WHERE id = :id AND company_id = :c AND {pointer} RETURNING *"), params))
        .mappings()
        .all()
      )
  except DBAPIError as e:
    return None, e
  return [pg_row(r) for r in rows], None


_ORPHAN_BOOK = "Bokföringsverifikation utan transaktionskoppling; automatisk storno misslyckades. Manuell avstämning krävs."


@router.post("/transactions/{transaction_id}/book", summary="Book a transaction on explicit lines", response_model=None)
@with_route_context("transaction.book", require_write=True)
async def book_transaction(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """The booking dialog: a verifikat on the caller's own lines, linked to the transaction in a CAS on its pointer.
  Refuses an already-booked row, warns on a booking-time duplicate (force=true bound to the reviewed candidate), a
  twin/orphaned 19xx counter line, importmoms without its base, a bank line on the wrong side or in the row's foreign
  amount, and asks about the booking-time warnings until they are acknowledged; a posted verifikat that loses the link
  race is reversed (storno)."""
  try:
    body = zod_output(await validate_body(request, BookTransactionSchema))
  except ValidationFailed as failed:
    return failed.response
  session, company_id, user_id, log = ctx.session, ctx.company_id, ctx.user.id, ctx.log
  lines = body["lines"]

  transaction = await _transaction_row(ctx, transaction_id)
  if transaction is None:
    return JSONResponse({"error": "Transaction not found"}, status_code=404)

  # Booked already: the pointer, a bank_line voucher link or a posted verifikat booked from the row. A stale pointer at a
  # reversed verifikat does not block; the CAS UPDATE below replaces exactly that observed value.
  bookable = await is_booked.assert_transaction_bookable(session, company_id, transaction)
  if not bookable["ok"]:
    details = {"journal_entry_id": bookable["journalEntryId"], "via": bookable["via"]}
    if bookable.get("voucher"):
      details["voucher"] = bookable["voucher"]
    return error_response_from_code(bookable["code"], log, request_id=ctx.request_id, details=details)
  # The guards this booking runs, in order, for its decision record.
  checks = [passed("already_booked")]

  # Booking-time duplicate guard (felaktig bokföring per BFL when one movement gets two verifikationer). It judges the
  # lines too: a tax account booked straight from the bank after the skattekonto booked the same tax warns (issue #50).
  target = {
    **booking_duplicate.booking_target(transaction),
    "counter_lines": [{"account_number": ln["account_number"], "net": (ln.get("debit_amount") or 0) - (ln.get("credit_amount") or 0)} for ln in lines],
  }
  duplicate = await booking_duplicate_guard.run_booking_duplicate_guard(session, company_id, user_id, target, body, log)
  if not duplicate["ok"]:
    return error_response_from_code(duplicate["code"], log, details=duplicate["details"])
  checks.append(duplicate_check(duplicate["verdict"]))

  guard = await cash_accounts.guard_booked_counter_lines(session, company_id, [ln["account_number"] for ln in lines], transaction.get("cash_account_id"))
  if guard["refusedLedger"]:
    return error_response_from_code("TX_CATEGORIZE_ORPHANED_COUNTER_ACCOUNT", log, request_id=ctx.request_id, details={"accountNumber": guard["refusedLedger"]})
  repoint = guard["repointCashAccountId"]
  checks.append(passed("counter_legs"))

  # Importmoms on 2615/2625/2635 with no ruta 50 line (#83).
  import_vat = await refuse_import_vat_without_base(session, company_id, lines)
  if import_vat:
    return error_response_from_code(
      import_vat.code, log, request_id=ctx.request_id, message_sv=import_vat.message_sv, message_en=import_vat.message_en, details=import_vat.details
    )

  # Series: the dialog's explicit pick, else the bank account's the row will sit on, else the engine's per-type default.
  voucher_series = body.get("voucher_series") or await resolve_cash_account_voucher_series(session, company_id, repoint or transaction.get("cash_account_id"))
  settlement_account = await resolve_settlement_account(session, company_id, repoint or transaction.get("cash_account_id"), log, transaction.get("currency"))

  amount, currency = transaction["amount"], transaction.get("currency")
  if not books_bank_line_in_bank_direction(lines, settlement_account, amount):
    refusal = bank_line_direction_refusal(amount, currency, settlement_account)
    return error_response_from_code(
      "TRANSACTION_BOOK_BANK_LINE_DIRECTION",
      log,
      request_id=ctx.request_id,
      message_sv=refusal["message_sv"],
      message_en=refusal["message_en"],
      details={"settlement_account": settlement_account, "required_side": refusal["required_side"]},
    )
  checks.append(passed("bank_line_direction"))

  # A foreign row with no SEK value whose bank line is its foreign amount: refused; kronor typed from the bank statement
  # still book (accounted#58).
  if books_foreign_amount_as_kronor(lines, settlement_account, transaction):
    message_sv, message_en = _foreign_as_kronor_messages(amount, currency, settlement_account)
    return error_response_from_code(
      "TX_MISSING_SEK_VALUE",
      log,
      request_id=ctx.request_id,
      message_sv=message_sv,
      message_en=message_en,
      details={"currency": currency, "settlement_account": settlement_account},
    )

  # The lines are the person's own: the booking-time warnings apply. Duplicates are this door's own guard above.
  warned = await run_voucher_warnings_guard(
    session,
    company_id,
    {"entry_date": body["entry_date"], "description": body["description"], "lines": lines},
    log,
    acknowledged=body.get("acknowledged_warnings"),
    check_duplicates=False,
  )
  if not warned["ok"]:
    return error_response_from_code(warned["code"], log, request_id=ctx.request_id, details=warned["details"])

  # What was on offer, taken before the booking.
  suggestion_snapshot = await suggestion_log.snapshot_suggestions(session, company_id, [transaction_id])

  entry_input: dict[str, Any] = {
    "fiscal_period_id": body["fiscal_period_id"],
    "entry_date": body["entry_date"],
    "description": body["description"],
    "source_type": "bank_transaction",
    "source_id": transaction_id,
    "bank_booking_context": [bank_booking_context(transaction, settlement_account, repoint)],
    "lines": lines,
  }
  if voucher_series:
    entry_input["voucher_series"] = voucher_series

  def storno_event() -> dict[str, Any]:
    # A verifikat that never got its bank row is reversed by the door, dated the day it does so.
    return bank_line_storno_business_event(transaction_id, today_iso_stockholm(), link_basis_columns("system_derived"))

  try:
    # No commit method: the engine derives it from the actor in scope. The voucher carries the rules its decision was made
    # under.
    journal_entry = await posting_port.post_journal_entry(
      session,
      company_id,
      user_id,
      # The person booked this verifikat from the bank line, on their own rows.
      event=lambda: bank_line_booking_business_event(transaction, {"link_basis": link_basis_columns("user_created")}),
      input_=entry_input,
      rubric_version=suggestion_snapshot.get("ruleVersion"),
    )
  except Exception as err:
    typed = bookkeeping_error_response(err)
    if typed is not None:
      return typed
    # Untyped errors map to Swedish: the raw message is logged and never reaches the user verbatim (#337).
    log.error("failed to create journal entry on book", error=repr(err))  # noqa: TRY400 - logged as the TS log.error did
    return JSONResponse({"error": get_error_message(err, context="transaction")}, status_code=400)
  journal_entry_id = journal_entry["id"]
  await record_voucher_warnings_acknowledged(
    session,
    company_id=company_id,
    user_id=user_id,
    journal_entry_id=str(journal_entry_id),
    warnings=warned["acknowledged"],
    door="bank_row_booking",
    log=log,
  )

  values: dict[str, Any] = {
    "journal_entry_id": journal_entry_id,
    "is_business": True,
    "is_ignored": False,
    "category": "uncategorized",
    **link_basis_columns("user_created"),
  }
  if repoint:
    values["cash_account_id"] = repoint
  # The link's guard refuses with CASH_ACCOUNT_OPERATION_BUSY while another booking of the company is being numbered, and
  # changes nothing: tried again before the posted verifikat is given up (#203).
  updated, update_error = await retry_while_cash_account_busy(
    lambda: _link_transaction(ctx, transaction_id, values, transaction.get("journal_entry_id")), lambda outcome: is_cash_account_busy(outcome[1])
  )
  if update_error is not None:
    await reverse_orphaned_journal_entry(session, company_id, user_id, journal_entry_id, _ORPHAN_BOOK, storno_event)
    return error_response(update_error, log, request_id=ctx.request_id)
  if not updated:
    # Another request linked this transaction after our read: storno the posted orphan.
    await reverse_orphaned_journal_entry(session, company_id, user_id, journal_entry_id, _ORPHAN_BOOK, storno_event)
    return error_response_from_code("TX_CATEGORIZE_RACE", log, request_id=ctx.request_id)

  booked_lines = [
    {"account": ln["account_number"], "debit": to_double(ln.get("debit_amount") or 0), "credit": to_double(ln.get("credit_amount") or 0)}
    for ln in journal_entry.get("lines") or []
  ]
  await suggestion_log.record_decisions(
    session,
    suggestion_snapshot,
    [
      {
        "transactionId": transaction_id,
        "final": suggestion_log.final_from_lines(str(journal_entry_id), booked_lines, [settlement_account]),
        "checks": checks,
      }
    ],
    user_id,
  )

  # A hunt- or hand-matched inbox item is consumed by this booking (best-effort, logged inside).
  await inbox_underlag.propagate_underlag_for_booked_transaction(session, company_id, transaction_id, journal_entry_id)

  # A typed line on another bank-fed account (a transfer to the savings account) meets that account's open row. Best-effort.
  await voucher_bank_link.link_other_account_rows(
    session,
    company_id,
    user_id,
    {"journal_entry_id": journal_entry_id, "entry_date": journal_entry["entry_date"], "lines": lines},
    [settlement_account],
    log,
  )

  with contextlib.suppress(Exception):  # non-critical
    await event_bus.emit(
      event(
        TransactionCategorized(
          transaction=updated[0], account=lines[0]["account_number"] if lines else "", tax_code="", user_id=str(user_id), company_id=str(company_id)
        )
      ),
      session=session,
    )

  return _json({"data": journal_entry, "journal_entry_id": journal_entry_id, "success": True})


def _foreign_as_kronor_messages(amount: Any, currency: str | None, settlement_account: str) -> tuple[str, str]:
  """The book route's TX_MISSING_SEK_VALUE texts (sv, en)."""
  shown = format_currency(abs(amount), currency)
  return (
    f"Transaktionen är på {shown} men saknar SEK-belopp och växelkurs, och bankraden på konto {settlement_account} står på beloppet i "
    + f"{currency} som om det vore kronor. Ange beloppet i kronor enligt kontoutdraget, eller hämta växelkursen för transaktionsdatumet "
    + "och försök igen.",
    f"The transaction is {shown} but has neither a SEK amount nor an exchange rate, and the bank line on account {settlement_account} "
    + f"carries the {currency} amount as if it were SEK. Enter the SEK amount from the bank statement, or fetch the exchange rate for the "
    + "transaction date and retry.",
  )


def bank_line_direction_refusal(amount: Any, currency: str | None, settlement_account: str) -> dict[str, str]:
  """The book route's TRANSACTION_BOOK_BANK_LINE_DIRECTION texts (book/route.ts): the bank line's side for a
  withdrawal (credit) or a deposit (debit), with the amount through formatCurrency(Math.abs(amount), currency).
  Pinned by tests/parity/banking/test_parity_banking_gate.py."""
  withdrawal = amount < 0
  shown = format_currency(abs(amount), currency)
  acct = settlement_account
  if withdrawal:
    message_sv = f"Transaktionen är ett uttag på {shown} från bankkontot, så konto {acct} ska stå i kredit. Lägg beloppet i kredit på {acct}, "
    message_sv += "eller kontrollera transaktionen om pengarna i själva verket kom in på kontot."
    message_en = f"The transaction is a withdrawal of {shown} from the bank account, so account {acct} must be credited. Credit {acct}, "
    message_en += "or check the transaction if the money in fact came into the account."
  else:
    message_sv = f"Transaktionen är en insättning på {shown} till bankkontot, så konto {acct} ska stå i debet. Lägg beloppet i debet på {acct}, "
    message_sv += "eller kontrollera transaktionen om pengarna i själva verket gick ut från kontot."
    message_en = f"The transaction is a deposit of {shown} into the bank account, so account {acct} must be debited. Debit {acct}, "
    message_en += "or check the transaction if the money in fact left the account."
  return {"message_sv": message_sv, "message_en": message_en, "required_side": "credit" if withdrawal else "debit"}


@router.post("/transactions/{transaction_id}/categorize", summary="Categorize a transaction", response_model=None)
@with_route_context("transaction.categorize", require_write=True)
async def categorize_transaction(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """The dashboard's categorize door: renders the outcome of categorize_core.categorize_transaction, the one booking path
  the v1 routes, the approval executor and the MCP tool share. A row a posted verifikat already books gets its flags
  updated and keeps its verifikat. A row's one click (review_shown false) on a proposal the direct-booking policy sends to
  a review is refused with TX_CATEGORIZE_REVIEW_REQUIRED, nothing written.

  A row dated in a momsperiod whose declaration is filed, booked with lines that declaration reads, is asked about first:
  409 TX_CATEGORIZE_VAT_PERIOD_FILED with the warning in details.warnings, until the same request comes back with
  confirm_filed_vat_period. The booking made past it is recorded on the verifikat."""
  try:
    booking = zod_output(await validate_body(request, DashboardCategorizeSchema, log=ctx.log, operation="transaction.categorize"))
  except ValidationFailed as failed:
    return failed.response
  in_bulk = booking.pop("in_bulk", None)
  confirmed_filed_vat = booking.pop("confirm_filed_vat_period", None)
  # A selection (in_bulk) is booked without a review, and the box chosen for it is compared with a cost account's own ruta
  # 20-24 as a named box is; a single row's review shows the account's box.
  options: dict[str, Any] = {"on_booked": "update_flags", **({"without_review": True, "reverse_charge_box_chosen": True} if in_bulk else {})}

  # Asked on every send, so a booking confirmed past it is known as one. A private marking carries no moms and is never
  # asked.
  filed_vat = (
    await filed_vat_categorize.filed_period_categorize_warning(ctx.session, ctx.user.id, ctx.company_id, transaction_id, booking, **options, log=ctx.log)
    if booking["is_business"]
    else None
  )
  if filed_vat and not confirmed_filed_vat:
    return error_response_from_code("TX_CATEGORIZE_VAT_PERIOD_FILED", ctx.log, request_id=ctx.request_id, details={"warnings": [filed_vat]})

  outcome = await categorize_core.categorize_transaction(ctx.session, ctx.user.id, ctx.company_id, transaction_id, booking, **options, log=ctx.log)
  if not outcome["ok"]:
    details = outcome.get("details")
    # The dashboard reads account_numbers from the top level as well as from details: this refusal keeps its own envelope.
    if outcome["code"] == "ACCOUNTS_NOT_IN_CHART":
      return accounts_not_in_chart_response(AccountsNotInChartError((details or {}).get("account_numbers") or []))
    message = outcome.get("message") or {}
    # Both locales or neither (error_response_from_code's contract).
    texts = {"message_sv": message["sv"], "message_en": message["en"]} if message.get("en") else {}
    return error_response_from_code(outcome["code"], ctx.log, request_id=ctx.request_id, details=details, **texts)
  if outcome["dryRun"]:
    raise RuntimeError("categorize: unexpected dry-run outcome")

  booked = outcome["booked"]
  if filed_vat and booked["journal_entry_created"] and booked["journal_entry_id"]:
    await record_voucher_warnings_acknowledged(
      ctx.session,
      company_id=ctx.company_id,
      user_id=ctx.user.id,
      journal_entry_id=str(booked["journal_entry_id"]),
      warnings=[filed_vat],
      door="dashboard_categorize",
      log=ctx.log,
    )
  return _json(
    {
      "success": True,
      "journal_entry_created": booked["journal_entry_created"],
      "journal_entry_id": booked["journal_entry_id"],
      # Always null: a verifikat that cannot be created is refused with a typed 409 (#1947). Kept for client compatibility.
      "journal_entry_error": None,
      "category": booked["category"],
      **({"already_had_journal_entry": True} if booked["already_had_journal_entry"] else {}),
    }
  )
