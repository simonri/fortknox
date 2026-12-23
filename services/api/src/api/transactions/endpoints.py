"""Bank transaction routes (ports of src/app/api/transactions/[id]/**, banking.api.01):

  PATCH  /transactions/{id}/cash-account     move an unbooked row to another of the company's cash accounts
  POST   /transactions/{id}/attach-document  pin an underlag to a transaction (propagated at once when booked)
  DELETE /transactions/{id}/attach-document  take the pinned underlag off again (refused once on a verifikat)
  POST  /transactions/{id}/book             book a transaction on explicit lines (the booking dialog)
  POST  /transactions/{id}/categorize       categorize: business/private, a category or template, invoice match

Success shapes and failure envelopes are those of the TS routes.
"""

import contextlib
from datetime import date
from typing import Any

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.accounts.account_override import reconcile_rc_basis_with_cost_account
from api.accounts.account_validation import collect_mapping_result_accounts, find_unresolvable_accounts
from api.agent import service as operations
from api.bookkeeping import engine
from api.bookkeeping.booking_templates import build_mapping_result_from_template, get_template_by_id, validate_template_for_entity
from api.bookkeeping.cancel_orphaned_entry import reverse_orphaned_journal_entry
from api.bookkeeping.cash_account_voucher_series import resolve_cash_account_voucher_series
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.counterparty_templates import (
  build_mapping_result_from_counterparty_template,
  load_counterparty_template_match,
  upsert_counterparty_template,
)
from api.bookkeeping.invoice_entries import bank_booking_context, books_bank_line_in_bank_direction
from api.bookkeeping.mapping_engine import apply_settlement_account, save_user_mapping_rule
from api.bookkeeping.period_service import get_earliest_fiscal_period_start
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import AccountsNotInChartError, accounts_not_in_chart_response, bookkeeping_error_response
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.bookkeeping.transaction_entries import create_transaction_journal_entry
from api.bookkeeping.vat_amount_override import apply_vat_amount_override
from api.cash_accounts import service as cash_accounts
from api.cash_accounts.manage import CashAccountOperationContext
from api.common.api_schemas.banking import BookTransactionSchema, CategorizeTransactionSchema, MoveTransactionCashAccountSchema
from api.common.api_schemas.salary import AttachDocumentSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code, get_structured_error
from api.common.format import format_currency
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.companies.entity_type import resolve_company_entity_type
from api.events.bus import event_bus
from api.events.types import TransactionCategorized, event
from api.invoices.service import OperationOutcome
from api.onboarding import service as onboarding
from api.public_v1 import service as public_v1
from api.transactions import booking_duplicate, document_attach, inbox_underlag, is_booked, manage
from api.transactions.categorize_core import fiscal_period_for_date
from api.transactions.invoice_match_suggestion import find_invoice_match_suggestion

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
    refusal = bank_line_direction_refusal(amount, transaction.get("currency"), settlement_account)
    return error_response_from_code(
      "TRANSACTION_BOOK_BANK_LINE_DIRECTION",
      log,
      request_id=ctx.request_id,
      message_sv=refusal["message_sv"],
      message_en=refusal["message_en"],
      details={"settlement_account": settlement_account, "required_side": refusal["required_side"]},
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


async def _ensure_fiscal_period(ctx: RouteContext, tx_date: str, fiscal_year_start_month: int, log: Any) -> bool:
  """ensureFiscalPeriod: an open period covering the date, created as the räkenskapsår when missing. A date before
  the company's first period never mints a year (#1825): the engine's pre-FY clamp books it on the first day."""
  session = ctx.session
  try:
    async with session.begin_nested():
      existing = (
        await session.execute(
          text(
            """SELECT id FROM fiscal_periods
               WHERE company_id = :c AND period_start <= CAST(:d AS date) AND period_end >= CAST(:d AS date) AND is_closed = false LIMIT 1"""
          ),
          {"c": ctx.company_id, "d": date.fromisoformat(tx_date)},
        )
      ).all()
  except DBAPIError:
    existing = []
  if existing:
    return True

  earliest = await get_earliest_fiscal_period_start(session, ctx.company_id)
  if earliest and tx_date < earliest:
    return True

  bounds = fiscal_period_for_date(tx_date, fiscal_year_start_month)
  period_start, period_end, name = bounds["period_start"], bounds["period_end"], bounds["name"]
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end)
          VALUES (:u, :c, :n, CAST(:s AS date), CAST(:e AS date))
          ON CONFLICT (company_id, period_start, period_end) DO UPDATE SET user_id = EXCLUDED.user_id, name = EXCLUDED.name
        """),
        {"u": ctx.user.id, "c": ctx.company_id, "n": name, "s": date.fromisoformat(period_start), "e": date.fromisoformat(period_end)},
      )
  except DBAPIError as e:
    log.error("failed to create fiscal period", error=str(e.orig))  # noqa: TRY400 - logged as the TS log.error did
    return False
  return True


_ORPHAN_CATEGORIZE = "Kategoriseringsverifikation utan transaktionskoppling; automatisk storno misslyckades. Manuell avstämning krävs."
_DOC_LINK_WARNING = "Verifikationen skapades men bilagan kunde inte länkas till den. Försök länka om bilagan manuellt."


async def _execute_soft(ctx: RouteContext, sql: str, params: dict[str, Any]) -> Any:
  """A write whose failure the TS read as `{ error }` and did not raise on."""
  try:
    async with ctx.session.begin_nested():
      result = await ctx.session.execute(text(sql), params)
      return result.mappings().all() if result.returns_rows else []
  except DBAPIError:
    return None


@router.post("/transactions/{transaction_id}/categorize", summary="Categorize a transaction", response_model=None)
@with_route_context("transaction.categorize", require_write=True)
async def categorize_transaction(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Business or private, by category, booking template or learned counterparty template: builds the mapping,
  books the verifikat and links it to the transaction in a CAS. Refuses an already-booked row, a booking-time
  duplicate (force bound to the candidate), an orphaned/twin counter leg, accounts missing from the kontoplan, a
  payment an open invoice covers (unless confirm_no_match) and a private marking in a locked period; a verifikat that
  cannot be created is a typed refusal, never a categorized-but-unbooked row (#1947)."""
  try:
    body = zod_output(await validate_body(request, CategorizeTransactionSchema, log=ctx.log, operation="transaction.categorize"))
  except ValidationFailed as failed:
    return failed.response
  session, company_id, request_id = ctx.session, ctx.company_id, ctx.request_id
  is_business = body["is_business"]
  category = body.get("category")

  transaction = await _transaction_row(ctx, transaction_id)
  if transaction is None:
    return error_response_from_code("TX_CATEGORIZE_TX_NOT_FOUND", ctx.log, request_id=request_id)
  tx_log = ctx.log.bind(transactionId=transaction_id)

  # Already-categorized fast path: just update flags, leave the verifikat alone.
  if transaction.get("journal_entry_id"):
    final_cat = (category or "uncategorized") if is_business else "private"
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE transactions SET is_business = :b, category = :cat, is_ignored = false WHERE id = :id AND company_id = :c"),
          {"b": is_business, "cat": final_cat, "id": transaction_id, "c": company_id},
        )
    except DBAPIError as e:
      tx_log.error("failed to update already-categorized transaction", error=str(e.orig))
      return error_response(e, tx_log, request_id=request_id)
    return _json(
      {
        "success": True,
        "journal_entry_created": False,
        "journal_entry_id": transaction["journal_entry_id"],
        "journal_entry_error": None,
        "category": final_cat,
        "already_had_journal_entry": True,
      }
    )

  bookable = await is_booked.assert_transaction_bookable(session, company_id, transaction)
  if not bookable["ok"]:
    return error_response_from_code(
      bookable["code"], tx_log, request_id=request_id, details={"journal_entry_id": bookable["journalEntryId"], "via": bookable["via"]}
    )

  verdict = await booking_duplicate.run_booking_duplicate_guard(session, company_id, ctx.user.id, booking_duplicate.booking_target(transaction), body, tx_log)
  if not verdict["ok"]:
    return error_response_from_code(verdict["code"], tx_log, request_id=request_id, details=verdict["details"])

  try:
    async with session.begin_nested():
      settings_rows = (
        (
          await session.execute(
            text("SELECT entity_type, fiscal_year_start_month, vat_registered FROM company_settings WHERE company_id = :c"), {"c": company_id}
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    settings_rows = []
  settings = dict(settings_rows[0]) if len(settings_rows) == 1 else None
  entity_type = await resolve_company_entity_type(session, company_id, settings.get("entity_type") if settings else None)
  fiscal_year_start_month = (settings or {}).get("fiscal_year_start_month") or 1
  vat_registered = (settings or {}).get("vat_registered")

  template_id = body.get("template_id")
  template = None
  if template_id:
    template = get_template_by_id(template_id)
    if not template:
      return error_response_from_code(
        "TX_CATEGORIZE_INVALID_TEMPLATE", tx_log, request_id=request_id, details={"templateId": template_id, "reason": "unknown_template"}
      )
    entity_validation = validate_template_for_entity(template, entity_type)
    if not entity_validation["valid"]:
      return error_response_from_code(
        "TX_CATEGORIZE_INVALID_TEMPLATE", tx_log, request_id=request_id, details={"templateId": template_id, "reason": entity_validation.get("error")}
      )
    final_category = template["fallback_category"] if is_business else "private"
    tx_log.info(
      "using template",
      template=template_id,
      templateName=template["name_sv"],
      category=final_category,
      debit=template.get("debit_account"),
      credit=template.get("credit_account"),
    )
  else:
    final_category = (category or "uncategorized") if is_business else "private"
    tx_log.info("using category", category=final_category, vatTreatment=body.get("vat_treatment"), accountOverride=body.get("account_override"))

  counterparty_template_id = body.get("counterparty_template_id")
  vat_amount = body.get("vat_amount")
  if counterparty_template_id and is_business:
    match = await load_counterparty_template_match(session, company_id, counterparty_template_id)
    if not match:
      return error_response_from_code("NOT_FOUND", tx_log, request_id=request_id, details={"resource": "counterparty_template", "id": counterparty_template_id})
    mapping_result: Any = build_mapping_result_from_counterparty_template(match, transaction, entity_type, vat_registered)
    tx_log.info(
      "using counterparty template",
      counterparty=match.template["counterparty_name"],
      lines="multi" if match.template.get("line_pattern") else "simple",
    )
  elif template is not None:
    # Bridge until banking.delta.17 ports head's reconcileRcBasisWithChart call: the template always books the basis pair,
    # also beside a cost account that reports ruta 20-24 itself (4515).
    built = build_mapping_result_from_template(template, transaction, entity_type, vat_registered)
    mapping_result = reconcile_rc_basis_with_cost_account(dict(built), transaction["amount"], built["debit_account"], UNDEFINED)
    if vat_amount is not None:
      try:
        mapping_result = apply_vat_amount_override(mapping_result, transaction, template.get("vat_treatment"), vat_amount)
      except Exception as err:
        tx_log.warning("vat_amount rejected for template booking", error=str(err))
        return error_response_from_code(
          "TX_CATEGORIZE_INVALID_VAT_AMOUNT", tx_log, request_id=request_id, details={"vat_amount": vat_amount, "vat_treatment": template.get("vat_treatment")}
        )
  else:
    try:
      mapping_result = build_mapping_result_from_category(
        final_category, transaction, is_business, entity_type, body.get("vat_treatment"), vat_amount, vat_registered
      )
    except Exception as err:
      if vat_amount is None:
        raise
      tx_log.warning("vat_amount rejected for category booking", error=str(err))
      return error_response_from_code(
        "TX_CATEGORIZE_INVALID_VAT_AMOUNT", tx_log, request_id=request_id, details={"vat_amount": vat_amount, "vat_treatment": body.get("vat_treatment")}
      )

  settlement_account = await resolve_settlement_account(session, company_id, transaction.get("cash_account_id"), tx_log, transaction.get("currency"))
  mapping_result = dict(apply_settlement_account(mapping_result, settlement_account, transaction["amount"]))
  tx_log.info(
    "mapping resolved",
    debit=mapping_result.get("debit_account"),
    credit=mapping_result.get("credit_account"),
    allLinesComplete=mapping_result.get("all_lines_complete") or False,
    vatLineCount=len(mapping_result.get("vat_lines") or []),
  )

  account_override = body.get("account_override")
  if is_business and account_override and not template_id and not counterparty_template_id:
    try:
      async with session.begin_nested():
        found = (
          (
            await session.execute(
              text(
                """SELECT account_number, account_class, default_vat_treatment FROM chart_of_accounts
                   WHERE company_id = :c AND account_number = :a AND is_active = true"""
              ),
              {"c": company_id, "a": account_override},
            )
          )
          .mappings()
          .all()
        )
    except DBAPIError:
      found = []
    if len(found) != 1:
      return error_response_from_code("TX_CATEGORIZE_INVALID_ACCOUNT", tx_log, request_id=request_id, details={"accountNumber": account_override})
    account = found[0]
    if transaction["amount"] < 0:
      mapping_result["debit_account"] = account_override
    else:
      mapping_result["credit_account"] = account_override
    if account["account_class"] == 2:
      mapping_result["vat_lines"] = []
    # A reverse-charge cost line moved onto an account that reports ruta 20-24 itself keeps no basis pair (#2919).
    mapping_result = reconcile_rc_basis_with_cost_account(mapping_result, transaction["amount"], account_override, account["default_vat_treatment"])

  dimensions = body.get("dimensions")
  if dimensions:
    mapping_result["dimensions"] = dimensions

  if not mapping_result.get("debit_account") or not mapping_result.get("credit_account"):
    return error_response_from_code(
      "TX_CATEGORIZE_INVALID_MAPPING",
      tx_log,
      request_id=request_id,
      details={"debitAccount": mapping_result.get("debit_account"), "creditAccount": mapping_result.get("credit_account")},
    )

  # #1643 problem 4: never book the counter leg onto an orphaned ledger or a twin of the own bank account.
  guarded = await cash_accounts.guard_counter_legs(session, company_id, mapping_result, settlement_account, transaction.get("cash_account_id"))
  if guarded["refusedLedger"]:
    return error_response_from_code(
      "TX_CATEGORIZE_ORPHANED_COUNTER_ACCOUNT", tx_log, request_id=request_id, details={"accountNumber": guarded["refusedLedger"]}
    )
  mapping_result = guarded["mappingResult"]

  missing = await find_unresolvable_accounts(session, company_id, collect_mapping_result_accounts(mapping_result))
  if missing:
    tx_log.warning("mapping references inactive/unknown accounts", missingAccounts=missing)
    return accounts_not_in_chart_response(AccountsNotInChartError(missing))

  suggestion = await find_invoice_match_suggestion(
    session,
    company_id,
    {
      "transaction": transaction,
      "debitAccount": mapping_result["debit_account"],
      "creditAccount": mapping_result["credit_account"],
      "isBusiness": is_business,
      "confirmNoMatch": body.get("confirm_no_match"),
    },
    tx_log,
  )
  if suggestion:
    return error_response_from_code(suggestion["code"], tx_log, request_id=request_id, details=suggestion["details"])

  await _ensure_fiscal_period(ctx, transaction["date"], fiscal_year_start_month, tx_log)

  # #1661: a private marking books eget uttag/insättning, so a locked period refuses it like any verifikat.
  if not is_business:
    private_lock = await public_v1.check_period_lock(session, company_id, transaction["date"])
    if private_lock.get("locked"):
      return error_response_from_code(
        "TX_CATEGORIZE_PRIVATE_PERIOD_LOCKED",
        tx_log,
        request_id=request_id,
        details={
          "transaction_date": transaction["date"],
          "reason": private_lock.get("reason"),
          "fiscal_period_id": private_lock.get("fiscal_period_id"),
          "suggested_action": "ignore",
        },
      )

  journal_entry_created = False
  journal_entry_id: str | None = None
  document_link_warning: str | None = None
  try:
    journal_entry = await create_transaction_journal_entry(session, company_id, ctx.user.id, transaction, mapping_result)
    if journal_entry:
      journal_entry_created = True
      journal_entry_id = str(journal_entry["id"])
  except Exception as err:
    tx_log.error("failed to create transaction journal entry", error=repr(err))
    if isinstance(err, AccountsNotInChartError):
      return accounts_not_in_chart_response(err)
    # Fail closed (#1947): nothing is persisted when the verifikat fails; the raw message never reaches the user.
    structured = get_structured_error(err)
    return error_response_from_code(
      "TX_CATEGORIZE_JOURNAL_ENTRY_FAILED",
      tx_log,
      request_id=request_id,
      message_sv=get_error_message(err, context="transaction"),
      message_en=get_error_message(err, context="transaction", locale="en"),
      details={"cause": structured.code},
    )

  if not journal_entry_id:
    period_lock = await public_v1.check_period_lock(session, company_id, transaction["date"])
    if period_lock.get("locked"):
      details = {"transaction_date": transaction["date"], "reason": period_lock.get("reason"), "fiscal_period_id": period_lock.get("fiscal_period_id")}
      if not is_business:
        details["suggested_action"] = "ignore"
      return error_response_from_code("PERIOD_LOCKED" if is_business else "TX_CATEGORIZE_PRIVATE_PERIOD_LOCKED", tx_log, request_id=request_id, details=details)
    return error_response_from_code(
      "NO_OPEN_PERIOD_FOR_DATE", tx_log, request_id=request_id, details={"transaction_date": transaction["date"], "reason": "no_fiscal_period"}
    )

  # Learning writes only after a posted verifikat; a mirrored refund (direction_mismatch) is not learned.
  if is_business and transaction.get("merchant_name") and not mapping_result.get("direction_mismatch"):
    try:
      await save_user_mapping_rule(
        session,
        company_id,
        transaction["merchant_name"],
        mapping_result["debit_account"],
        mapping_result["credit_account"],
        not is_business,
        body.get("user_description"),
        template_id,
      )
    except Exception as err:
      tx_log.warning("failed to save mapping rule (non-critical)", error=str(err))
  try:
    await upsert_counterparty_template(session, company_id, transaction, mapping_result, "user_approved")
  except Exception as err:
    tx_log.warning("failed to upsert counterparty template (non-critical)", error=str(err))

  if transaction.get("receipt_id"):
    try:
      # The receipt is read inside the company (Accounted's RLS receipts_select).
      rows = await _execute_soft(
        ctx, "SELECT document_id FROM receipts WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction["receipt_id"], "c": company_id}
      )
      receipt = rows[0] if rows and len(rows) == 1 else None
      if receipt and receipt["document_id"]:
        await _execute_soft(
          ctx,
          "UPDATE document_attachments SET journal_entry_id = :je WHERE id = :d AND company_id = :c",
          {"je": journal_entry_id, "d": receipt["document_id"], "c": company_id},
        )
    except Exception as link_err:
      tx_log.warning("failed to link receipt document (non-critical)", error=str(link_err))
  elif transaction.get("document_id"):
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE document_attachments SET journal_entry_id = :je WHERE id = CAST(:d AS uuid) AND company_id = :c"),
          {"je": journal_entry_id, "d": transaction["document_id"], "c": company_id},
        )
    except DBAPIError as link_err:
      tx_log.error("failed to link transaction document", error=str(link_err.orig), documentId=transaction["document_id"])
      document_link_warning = _DOC_LINK_WARNING

  inbox_item_id = body.get("inbox_item_id")
  if inbox_item_id:
    try:
      rows = await _execute_soft(
        ctx, "SELECT document_id FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": inbox_item_id, "c": company_id}
      )
      item = rows[0] if rows and len(rows) == 1 else None
      if item and item["document_id"]:
        await _execute_soft(
          ctx,
          "UPDATE document_attachments SET journal_entry_id = :je WHERE id = :d AND company_id = :c",
          {"je": journal_entry_id, "d": item["document_id"], "c": company_id},
        )
      await _execute_soft(
        ctx,
        "UPDATE invoice_inbox_items SET matched_transaction_id = :t, created_journal_entry_id = :je WHERE id = CAST(:id AS uuid) AND company_id = :c",
        {"t": transaction_id, "je": journal_entry_id, "id": inbox_item_id, "c": company_id},
      )
    except Exception as inbox_err:
      tx_log.warning("failed to sync inbox item after booking (non-critical)", error=str(inbox_err))

  updated, update_error = await _link_transaction(
    ctx, transaction_id, {"is_business": is_business, "category": final_category, "is_ignored": False, "journal_entry_id": journal_entry_id}, None
  )
  if update_error is not None:
    tx_log.error("failed to update transaction", error=str(update_error.orig))
    await reverse_orphaned_journal_entry(session, company_id, ctx.user.id, journal_entry_id, _ORPHAN_CATEGORIZE)
    return error_response(update_error, tx_log, request_id=request_id)
  if not updated:
    await reverse_orphaned_journal_entry(session, company_id, ctx.user.id, journal_entry_id, _ORPHAN_CATEGORIZE)
    return error_response_from_code("TX_CATEGORIZE_RACE", tx_log, request_id=request_id)

  # Flag inbox underlag already matched to this transaction as booked, whatever the entry point (post-CAS).
  try:
    matched = (
      await _execute_soft(
        ctx,
        """SELECT id, document_id FROM invoice_inbox_items
           WHERE company_id = :c AND matched_transaction_id = CAST(:t AS uuid) AND created_journal_entry_id IS NULL""",
        {"c": company_id, "t": transaction_id},
      )
      or []
    )
    for inbox in matched:
      if inbox["document_id"]:
        await _execute_soft(
          ctx,
          "UPDATE document_attachments SET journal_entry_id = :je WHERE id = :d AND company_id = :c",
          {"je": journal_entry_id, "d": inbox["document_id"], "c": company_id},
        )
      await _execute_soft(
        ctx,
        "UPDATE invoice_inbox_items SET created_journal_entry_id = :je WHERE id = :id AND company_id = :c",
        {"je": journal_entry_id, "id": inbox["id"], "c": company_id},
      )
  except Exception as inbox_err:
    tx_log.warning("failed to flag matched inbox items after booking (non-critical)", error=str(inbox_err))

  vat_lines = mapping_result.get("vat_lines") or []
  await _emit_categorized(
    ctx, updated[0], mapping_result["debit_account"], vat_lines[0]["account_number"] if vat_lines and vat_lines[0].get("account_number") else ""
  )

  return _json(
    {
      "success": True,
      "journal_entry_created": journal_entry_created,
      "journal_entry_id": journal_entry_id,
      "journal_entry_error": None,
      "document_link_warning": document_link_warning,
      "category": final_category,
    }
  )
