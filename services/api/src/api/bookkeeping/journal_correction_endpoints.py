"""The rättelse routes of a posted verifikat and its followable links (ports of
src/app/api/bookkeeping/journal-entries/[id]/{correct,correct-metadata,strike-lines,recordate,rattelse-log,
references,transactions}/route.ts; bookkeeping.api.02). The rules live in journal_entry_corrections and
storno_service, shared with the v1 operations and the MCP tools."""

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import journal_entry_corrections, journal_entry_references, journal_entry_transactions, posting_port, voucher_owner, voucher_warnings_guard
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.ledger_business_events import correction_business_events
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_row
from api.common.api_schemas.journal import CorrectEntryMetadataSchema, CorrectJournalEntryAppSchema, RecordateJournalEntrySchema, StrikeLinesSchema
from api.common.dates import today_iso_stockholm
from api.common.errors import error_response_from_code
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.reconciliation import voucher_bank_link
from api.vat import moved_correction_vat

_PREFIX = "/bookkeeping/journal-entries/{entry_id}"
_PRIVATE = {"Cache-Control": "private, no-store"}


def _ctx(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


def _answer(outcome: OperationOutcome, ctx: RouteContext) -> Response:
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data})


async def _original_as_posted(ctx: RouteContext, entry_id: str) -> dict[str, Any] | None:
  """The verifikat being corrected as the route reads it for the blocks: `.select('id, entry_date, fiscal_period_id,
  source_type, lines:journal_entry_lines(account_number, debit_amount, credit_amount)').maybeSingle()`, whose error the
  TS ignored (a verifikat that is not there is correct_entry's refusal)."""
  try:
    async with ctx.session.begin_nested():
      head = (
        (
          await ctx.session.execute(
            text("""
              SELECT id, entry_date, fiscal_period_id, source_type FROM journal_entries
               WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
            """),
            {"id": entry_id, "c": ctx.company_id},
          )
        )
        .mappings()
        .one_or_none()
      )
      if head is None:
        return None
      lines = (
        await ctx.session.execute(
          text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id"), {"id": head["id"]}
        )
      ).mappings()
      return {**pg_row(head), "lines": [pg_row(line) for line in lines]}
  except DBAPIError:
    return None


@router.post(f"{_PREFIX}/correct", summary="Correct a posted verifikat (storno + rättelse)", response_model=None)
@with_route_context("bookkeeping.journal-entry.correct", require_write=True)
async def correct_journal_entry(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, CorrectJournalEntryAppSchema))
  except ValidationFailed as e:
    return e.response

  # The verifikat being corrected, as posted: a block judges the rättelse as the pair it posts (these lines out on
  # this date, the new lines in), so one that leaves the moms of a filed period as it was is not warned about.
  original = await _original_as_posted(ctx, entry_id)

  # Where the pair lands: a locked or closed original is corrected in the first open period, and a pair that then
  # changes VAT is told which momsperiod the error belongs to. A refusal here is correct_entry's to give below.
  landing: dict[str, Any] | None = None
  if original:
    try:
      async with ctx.session.begin_nested():
        landing = await moved_correction_vat.correction_landing(ctx.session, ctx.company_id, original, body["lines"], body.get("entry_date"))
    except Exception:
      # Refused or unread: correct_entry runs the same check and answers.
      landing = None
  moved_to = landing["target"]["date"] if landing and landing["target"].get("moved") else None
  storno_date = moved_to or (original or {}).get("entry_date")

  # The corrected lines are typed: the booking-time VAT and revenue warnings apply. A rättelse mirrors its original
  # on purpose, so the duplicate half stays out.
  guard_input: voucher_warnings_guard.VoucherWarningsGuardInput = {
    "entry_date": body.get("entry_date") or moved_to or "",
    "description": body.get("description") or "",
    "lines": body["lines"],
    "replaces": {"entry_date": storno_date, "lines": original.get("lines") or []} if original and storno_date else None,
    "opening_balance": bool(original and original.get("source_type") == "opening_balance"),
  }
  voucher_guard = await voucher_warnings_guard.run_voucher_warnings_guard(
    ctx.session,
    ctx.company_id,
    guard_input,
    ctx.log,
    acknowledged=body.get("acknowledged_warnings"),
    check_duplicates=False,
    extra=[landing["vatWarning"]] if landing and landing.get("vatWarning") else [],
  )
  if not voucher_guard["ok"]:
    return error_response_from_code(voucher_guard["code"], ctx.log, request_id=ctx.request_id, details=voucher_guard["details"])

  options = {
    "description": body.get("description"),
    "allow_deep_chain": body.get("allow_deep_chain"),
    # The "Debet och kredit var omkastade" confirm (crm#1397).
    **({"sides_swapped": True} if body.get("sides_swapped") else {}),
    # The rättelse's own date; the storno keeps the original's. correct_entry finds its period (crm#1368).
    **({"new_entry_date": body["entry_date"]} if body.get("entry_date") else {}),
    # A locked or closed original: the storno (and, without a date of its own, the rättelse) is dated in the first open
    # period.
    "in_first_open_period_when_locked": True,
  }
  # While POSTING_EVENTS is on, ledger.storno and ledger.correction of the verifikat, which the person asked for
  # (user_created), each linked to its own new verifikat.
  result = await posting_port.correct_journal_entry(
    ctx.session,
    ctx.company_id,
    ctx.user.id,
    entry_id=entry_id,
    **correction_business_events(entry_id=entry_id, occurred_on=today_iso_stockholm, link_basis=lambda: link_basis_columns("user_created")),
    correction={"lines": body["lines"], "options": options},
  )
  corrected_id = ((result or {}).get("corrected") or {}).get("id")
  if corrected_id:
    await voucher_warnings_guard.record_voucher_warnings_acknowledged(
      ctx.session,
      company_id=ctx.company_id,
      user_id=ctx.user.id,
      journal_entry_id=corrected_id,
      warnings=voucher_guard["acknowledged"],
      door="dashboard_correction",
      log=ctx.log,
    )
    # The corrected verifikat meets an open bank row it books.
    await voucher_bank_link.link_open_bank_rows_to_corrected_voucher(ctx.session, ctx.company_id, ctx.user.id, corrected_id, ctx.log)
  # The object the verifikat books, if any: the correction is a new verifikat the object does not point at, so the
  # answer names it.
  owned_by = await voucher_owner.voucher_owner_or_null(ctx.session, ctx.company_id, {"id": entry_id})
  return JSONResponse({"data": result, "owned_by": owned_by})


@router.post(f"{_PREFIX}/correct-metadata", summary="Metadata rättelse of a posted verifikat", response_model=None)
@with_route_context("bookkeeping.journal_entry.correct_metadata", require_write=True)
async def correct_metadata(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  """BFL 5 kap 9 §: the description and/or the date (within the same fiscal period) of a POSTED verifikat, without a
  rättelseverifikation. correct_entry_metadata enforces everything and logs to journal_entry_rattelse_log before the
  carve-out UPDATE; a cross-period move stays on the recordate (storno) flow."""
  try:
    body = zod_output(await validate_body(request, CorrectEntryMetadataSchema))
  except ValidationFailed as e:
    return e.response
  outcome = await journal_entry_corrections.correct_journal_entry_metadata(_ctx(ctx), entry_id, body)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  # A date moved onto a bank row's: the verifikat meets the open row it now books.
  if journal_entry_corrections.rattelse_moved_date(outcome.data):
    await voucher_bank_link.link_open_bank_rows_to_corrected_voucher(ctx.session, ctx.company_id, ctx.user.id, entry_id, ctx.log)
  return JSONResponse({"data": outcome.data})


@router.post(f"{_PREFIX}/strike-lines", summary="Inline line rättelse of a posted verifikat", response_model=None)
@with_route_context("bookkeeping.journal_entry.strike_lines", require_write=True)
async def strike_lines(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, StrikeLinesSchema))
  except ValidationFailed as e:
    return e.response
  outcome = await journal_entry_corrections.strike_journal_entry_lines(_ctx(ctx), entry_id, body)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  # The verifikat as the rättelse left it meets an open bank row it books, as a posting does: a line added on a bank
  # account books one from now on.
  await voucher_bank_link.link_open_bank_rows_to_corrected_voucher(ctx.session, ctx.company_id, ctx.user.id, entry_id, ctx.log)
  return JSONResponse({"data": outcome.data})


@router.post(f"{_PREFIX}/recordate", summary="Move a posted verifikat to another date (storno + re-post)", response_model=None)
@with_route_context("bookkeeping.journal-entry.recordate", require_write=True)
async def recordate(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, RecordateJournalEntrySchema))
  except ValidationFailed as e:
    return e.response
  outcome = await journal_entry_corrections.redate_journal_entry(_ctx(ctx), entry_id, body, posting=lambda: {"linkBasis": link_basis_columns("user_created")})
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  # The verifikat posted on its new date meets an open bank row it books.
  corrected = outcome.data.get("corrected") if isinstance(outcome.data, dict) else None
  corrected_id = corrected.get("id") if isinstance(corrected, dict) else None
  if corrected_id:
    await voucher_bank_link.link_open_bank_rows_to_corrected_voucher(ctx.session, ctx.company_id, ctx.user.id, corrected_id, ctx.log)
  return JSONResponse({"data": outcome.data})


@router.get(f"{_PREFIX}/rattelse-log", summary="The verifikat's inline rättelse history", response_model=None)
@with_route_context("bookkeeping.journal_entry.rattelse_log")
async def rattelse_log(ctx: RouteContext, entry_id: str) -> Response:
  # An id that is not a uuid names no verifikat: 404 before the query, which Postgres refused with a uuid parse
  # error (answered as a 500).
  if not is_uuid(entry_id):
    return operations.session_failure_response(OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOT_FOUND"), ctx.log, ctx.request_id)
  return _answer(await journal_entry_corrections.get_journal_entry_rattelse_log(_ctx(ctx), entry_id), ctx)


@router.get(f"{_PREFIX}/references", summary="The underlag the verifikat refers to", response_model=None)
@with_route_context("journal_entry.references")
async def references(ctx: RouteContext, entry_id: str) -> Response:
  refs = await journal_entry_references.get_journal_entry_underlag_references(ctx.session, ctx.company_id, entry_id)
  # The object the verifikat books, or null: the view leads Vänd and Rätta with that object's own action. Advice
  # only, so a failed lookup answers null.
  owned_by = await voucher_owner.voucher_owner_or_null(ctx.session, ctx.company_id, {"id": entry_id})
  return JSONResponse({"data": {"references": refs, "owned_by": owned_by}}, headers=_PRIVATE)


@router.get(f"{_PREFIX}/transactions", summary="The bank and skattekonto rows the verifikat was booked from", response_model=None)
@with_route_context("journal_entry.transactions")
async def transactions(ctx: RouteContext, entry_id: str) -> Response:
  refs = await journal_entry_transactions.get_journal_entry_linked_transactions(ctx.session, ctx.company_id, entry_id)
  return JSONResponse({"data": {"transactions": refs}}, headers=_PRIVATE)
