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
from api.bookkeeping import engine
from api.bookkeeping.cancel_orphaned_entry import reverse_orphaned_journal_entry
from api.bookkeeping.cash_account_voucher_series import resolve_cash_account_voucher_series
from api.bookkeeping.invoice_entries import bank_booking_context, books_bank_line_in_bank_direction
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import bookkeeping_error_response
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.cash_accounts import service as cash_accounts
from api.cash_accounts.manage import CashAccountOperationContext
from api.common.api_schemas.banking import BookTransactionSchema, MoveTransactionCashAccountSchema
from api.common.api_schemas.salary import AttachDocumentSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.format import format_currency
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.events.bus import event_bus
from api.events.types import TransactionCategorized, event
from api.invoices.service import OperationOutcome
from api.onboarding import service as onboarding
from api.transactions import booking_duplicate, document_attach, inbox_underlag, is_booked, manage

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
  that one is already räkenskapsinformation (api.transactions.document_attach, shared with v1 and MCP)."""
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


async def _emit_categorized(ctx: RouteContext, transaction: dict[str, Any], account: str, tax_code: str) -> None:
  await event_bus.emit(
    event(TransactionCategorized(transaction=transaction, account=account, tax_code=tax_code, user_id=str(ctx.user.id), company_id=str(ctx.company_id))),
    session=ctx.session,
  )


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
  twin/orphaned 19xx counter line, and a bank line on the wrong side; a posted verifikat that loses the link race is
  reversed (storno)."""
  try:
    body = zod_output(await validate_body(request, BookTransactionSchema))
  except ValidationFailed as failed:
    return failed.response
  lines = body["lines"]
  log = ctx.log

  transaction = await _transaction_row(ctx, transaction_id)
  if transaction is None:
    return JSONResponse({"error": "Transaction not found"}, status_code=404)

  bookable = await is_booked.assert_transaction_bookable(ctx.session, ctx.company_id, transaction)
  if not bookable["ok"]:
    return error_response_from_code(
      bookable["code"], log, request_id=ctx.request_id, details={"journal_entry_id": bookable["journalEntryId"], "via": bookable["via"]}
    )

  # Booking-time duplicate guard (felaktig bokföring per BFL when one movement gets two verifikationer).
  verdict = await booking_duplicate.run_booking_duplicate_guard(
    ctx.session, ctx.company_id, ctx.user.id, booking_duplicate.booking_target(transaction), body, log
  )
  if not verdict["ok"]:
    return error_response_from_code(verdict["code"], log, details=verdict["details"])

  guard = await cash_accounts.guard_booked_counter_lines(
    ctx.session, ctx.company_id, [ln["account_number"] for ln in lines], transaction.get("cash_account_id")
  )
  if guard["refusedLedger"]:
    return error_response_from_code("TX_CATEGORIZE_ORPHANED_COUNTER_ACCOUNT", log, request_id=ctx.request_id, details={"accountNumber": guard["refusedLedger"]})
  repoint = guard["repointCashAccountId"]

  voucher_series = body.get("voucher_series") or await resolve_cash_account_voucher_series(
    ctx.session, ctx.company_id, repoint or transaction.get("cash_account_id")
  )
  settlement_account = await resolve_settlement_account(
    ctx.session, ctx.company_id, repoint or transaction.get("cash_account_id"), log, transaction.get("currency")
  )

  amount = transaction["amount"]
  if not books_bank_line_in_bank_direction(lines, settlement_account, amount):
    withdrawal = amount < 0
    shown = format_currency(abs(amount), transaction.get("currency"))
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
    return error_response_from_code(
      "TRANSACTION_BOOK_BANK_LINE_DIRECTION",
      log,
      request_id=ctx.request_id,
      message_sv=message_sv,
      message_en=message_en,
      details={"settlement_account": settlement_account, "required_side": "credit" if withdrawal else "debit"},
    )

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
  try:
    journal_entry = await engine.create_journal_entry(ctx.session, ctx.company_id, ctx.user.id, entry_input)
  except Exception as err:
    typed = bookkeeping_error_response(err)
    if typed is not None:
      return typed
    # Untyped errors map to Swedish: the raw message is logged and never reaches the user verbatim (#337).
    log.error("failed to create journal entry on book", error=repr(err))  # noqa: TRY400 - logged as the TS log.error did
    return JSONResponse({"error": get_error_message(err, context="transaction")}, status_code=400)

  values: dict[str, Any] = {"journal_entry_id": journal_entry["id"], "is_business": True, "is_ignored": False, "category": "uncategorized"}
  if repoint:
    values["cash_account_id"] = repoint
  updated, update_error = await _link_transaction(ctx, transaction_id, values, transaction.get("journal_entry_id"))
  if update_error is not None:
    await reverse_orphaned_journal_entry(ctx.session, ctx.company_id, ctx.user.id, journal_entry["id"], _ORPHAN_BOOK)
    return error_response(update_error, log, request_id=ctx.request_id)
  if not updated:
    # Another request linked this transaction after our read: storno the posted orphan.
    await reverse_orphaned_journal_entry(ctx.session, ctx.company_id, ctx.user.id, journal_entry["id"], _ORPHAN_BOOK)
    return error_response_from_code("TX_CATEGORIZE_RACE", log, request_id=ctx.request_id)

  # A hunt- or hand-matched inbox item is consumed by this booking (best-effort, logged inside).
  await inbox_underlag.propagate_underlag_for_booked_transaction(ctx.session, ctx.company_id, transaction_id, journal_entry["id"])

  with contextlib.suppress(Exception):  # non-critical
    await _emit_categorized(ctx, updated[0], lines[0]["account_number"] if lines else "", "")

  return _json({"data": journal_entry, "journal_entry_id": journal_entry["id"], "success": True})
