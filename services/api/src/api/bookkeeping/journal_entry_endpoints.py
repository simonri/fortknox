"""The verifikat routes (ports of src/app/api/bookkeeping/journal-entries/**/route.ts,
journal-entry-lines/[lineId]/retag, voucher-gaps, voucher-sequences/next and no-doc-required; bookkeeping.api.02).

Response shapes are the TS's: most answer the legacy `{ data }` / `{ error: string }`; the operation-shaped routes
answer the canonical `{ error: { code, message } }` envelope (the engine's typed errors through the route wrapper,
operation outcomes through the session door).
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import (
  engine,
  journal_entry_edits,
  journal_queries,
  journal_rpc,
  payment_sync,
  supplier_invoice_underlag,
  voucher_delete_guard,
  voucher_owner,
  voucher_warnings_guard,
)
from api.bookkeeping.cash_account_voucher_series import resolve_cash_account_voucher_series
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_error_code, pg_row
from api.bookkeeping.service import bookkeeping_error_response
from api.bookkeeping.voucher_series_resolver import resolve_default_series_for_source
from api.common.api_schemas.enums import VoucherSequenceNextQuerySchema
from api.common.api_schemas.journal import DASHBOARD_VOUCHER_SOURCE_TYPES, CommitJournalEntryDraftSchema, CreateJournalEntrySchema, RetagLineDimensionsSchema
from api.common.api_schemas.periods import SaveGapExplanationSchema, VoucherGapQuerySchema
from api.common.dates import today_iso_utc
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.invariants.uuid import is_uuid
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZBool, ZodModel, ZString, js_trim, max_len, safe_parse, zod_output
from api.dimensions import service as dimensions
from api.events.bus import event_bus
from api.events.types import JournalEntryDeleted, event
from api.reconciliation import voucher_bank_link

_PREFIX = "/bookkeeping/journal-entries"

_NOT_FOUND = "Verifikationen kunde inte hittas."

# lib/bookkeeping/rattelse-flags.ts: what one rattelse-flags request may ask about; the list asks in batches of this size.
RATTELSE_FLAGS_MAX_IDS = 200


def _operation_context(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


# ── GET /bookkeeping/journal-entries/rattelse-flags (before /{id}, which would capture it) ────────────────────


@router.get(f"{_PREFIX}/rattelse-flags", summary="Which of the given verifikat carry a rättelse", response_model=None)
@with_route_context("bookkeeping.journal_entries.rattelse_flags")
async def rattelse_flags(request: Request, ctx: RouteContext) -> Response:
  values = request.query_params.getlist("ids")
  ids = [js_trim(s) for s in (values[0] if values else "").split(",") if js_trim(s)]
  if not ids:
    return JSONResponse({"data": []})
  if len(ids) > RATTELSE_FLAGS_MAX_IDS:
    return JSONResponse({"error": f"Högst {RATTELSE_FLAGS_MAX_IDS} verifikat per anrop."}, status_code=400)
  try:
    async with ctx.session.begin_nested():
      rows = (
        await ctx.session.execute(
          text("SELECT journal_entry_id FROM journal_entry_rattelse_log WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[]))"),
          {"c": ctx.company_id, "ids": ids},
        )
      ).all()
  except DBAPIError:
    return JSONResponse({"error": "Kunde inte hämta rättelsemarkeringar"}, status_code=500)
  # new Set(...) keeps first-seen order.
  return JSONResponse({"data": list(dict.fromkeys(str(r[0]) for r in rows))})


# ── GET /bookkeeping/journal-entries/{id} ────────────────────────────────────────────────────────────────────


@router.get(f"{_PREFIX}/{{entry_id}}", summary="One verifikat with its lines", response_model=None)
@with_route_context("bookkeeping.journal_entry.get")
async def get_journal_entry(ctx: RouteContext, entry_id: str) -> Response:
  entry = await journal_queries.entry_with_lines(ctx.session, ctx.company_id, entry_id)
  if entry is None:
    # PostgREST's "no rows" message is raw English; the user just needs to know the verifikat is gone (matches the
    # JOURNAL_ENTRY_NOT_FOUND registry).
    return JSONResponse({"error": _NOT_FOUND}, status_code=404)
  return JSONResponse({"data": entry})


# ── DELETE /bookkeeping/journal-entries/{id} ─────────────────────────────────────────────────────────────────


@router.delete(f"{_PREFIX}/{{entry_id}}", summary="Delete a draft or the last verifikat of its series", response_model=None)
@with_route_context("bookkeeping.journal_entry.delete", require_write=True)
async def delete_journal_entry(ctx: RouteContext, entry_id: str) -> Response:
  """Registers that hang on a verifikat live outside the GL, with ON DELETE SET NULL FKs. delete_last_voucher reverts
  the utlägg, the supplier payment rows and the supplier invoice's paid state itself, in the same transaction (and
  refuses while an utlägg carries payout state); nothing here may touch those afterwards. Customer invoice payments are
  reverted by the payment sync below, whose links are read while the entry still exists. The documents the delete
  orphans are captured first, so a supplier invoice's retained document can be re-anchored to another of its
  verifikat."""
  session, company_id = ctx.session, ctx.company_id
  entry_before: dict[str, Any] | None = None
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text(
              "SELECT id, source_type, source_id, import_batch_id, reverses_id FROM journal_entries"
              + " WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"
            ),
            {"id": entry_id, "c": company_id},
          )
        )
        .mappings()
        .one_or_none()
      )
    entry_before = pg_row(row) if row is not None else None
  except DBAPIError:
    entry_before = None

  # An SIE-imported verifikat, or the storno of an undone SIE import, is never deletable: the database refuses it
  # (retain_sie_batch_entry, retain_sie_undo_reversal). Refuse here, before anything is read or reverted, with a typed
  # 409 that names the way out (PH 212, crm#1438).
  sie_block = await voucher_delete_guard.read_sie_delete_block(session, company_id, entry_before) if entry_before else None
  if sie_block:
    return error_response_from_code(voucher_delete_guard.SIE_DELETE_BLOCK_CODE[sie_block], ctx.log, request_id=ctx.request_id, details={"entry_id": entry_id})

  customer_payment_entry = entry_before if entry_before and payment_sync.is_customer_payment_source_type(entry_before["source_type"]) else None
  # Read now: after the delete the FKs are cleared and the rows can no longer be found by entry id. A failed read
  # refuses the delete (the wrapper's 500), so the sync never reverts the wrong share.
  payment_links = await payment_sync.load_payment_entry_links(session, company_id, customer_payment_entry) if customer_payment_entry else None

  try:
    async with session.begin_nested():
      linked_docs = [
        str(r[0])
        for r in await session.execute(
          text("SELECT id FROM document_attachments WHERE company_id = :c AND journal_entry_id = CAST(CAST(:id AS text) AS uuid)"),
          {"c": company_id, "id": entry_id},
        )
      ]
  except DBAPIError:
    linked_docs = []

  try:
    data = await engine.delete_last_voucher(session, company_id, entry_id)
  except journal_rpc.RpcError as error:
    # The same refusals raised by the triggers themselves (the state changed since the read above): an expected
    # answer, not a failure.
    raised_block = voucher_delete_guard.sie_delete_block_from_db_error(error)
    if raised_block:
      return error_response_from_code(
        voucher_delete_guard.SIE_DELETE_BLOCK_CODE[raised_block], ctx.log, request_id=ctx.request_id, details={"entry_id": entry_id}
      )
    ctx.log.error("delete_last_voucher failed", entryId=entry_id, error=error.message)
    return JSONResponse({"error": get_error_message(error, context="journal_entry", status_code=400)}, status_code=400)

  if customer_payment_entry:
    try:
      async with session.begin_nested():
        await payment_sync.sync_invoice_status_from_payment_entry(session, company_id, customer_payment_entry, payment_links)
    except Exception as sync_error:
      ctx.log.warning("payment status sync failed after delete", entryId=entry_id, error=repr(sync_error))

  reanchored = await supplier_invoice_underlag.reanchor_orphaned_supplier_invoice_documents(session, company_id, linked_docs)
  if reanchored > 0:
    ctx.log.info("re-anchored supplier invoice documents after voucher delete", entryId=entry_id, count=reanchored)

  await event_bus.emit(
    event(
      JournalEntryDeleted(
        entry_id=entry_id,
        voucher_series=data["voucher_series"],
        voucher_number=data["voucher_number"],
        user_id=str(ctx.user.id),
        company_id=str(company_id),
      )
    ),
    session=session,
  )
  return JSONResponse({"data": data})


# ── PATCH /bookkeeping/journal-entries/{id} ──────────────────────────────────────────────────────────────────


@router.patch(f"{_PREFIX}/{{entry_id}}", summary="Edit a draft verifikat in place", response_model=None)
@with_route_context("bookkeeping.journal_entry.update", require_write=True)
async def update_journal_entry(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  """Only drafts are editable (the engine refuses a committed entry with a 409; the immutability trigger is the
  backstop). Rules in journal_entry_edits, shared with the v1 operation journal-entries.update-draft."""
  try:
    body = zod_output(await validate_body(request, CreateJournalEntrySchema))
  except ValidationFailed as e:
    return e.response
  outcome = await journal_entry_edits.update_draft_journal_entry(_operation_context(ctx), entry_id, body)
  if not outcome.ok:
    # Typed bookkeeping errors keep the envelope this route has always answered (the entry form reads its details).
    typed = bookkeeping_error_response(outcome.error) if outcome.error is not None else None
    return typed if typed is not None else operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data})


# ── PATCH /bookkeeping/journal-entries/{id}/notes ────────────────────────────────────────────────────────────


class UpdateNotesSchema(ZodModel):
  notes: Annotated[ZString, max_len(2000)] | None


@router.patch(f"{_PREFIX}/{{entry_id}}/notes", summary="Set the verifikat's internal note", response_model=None)
@with_route_context("bookkeeping.journal_entry.notes", require_write=True)
async def update_journal_entry_notes(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  try:
    body = await validate_body(request, UpdateNotesSchema)
  except ValidationFailed as e:
    return e.response
  outcome = await journal_entry_edits.set_journal_entry_note(_operation_context(ctx), entry_id, body.notes)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": {"updated": True}})


# ── GET /bookkeeping/journal-entries/{id}/chain ──────────────────────────────────────────────────────────────

_MAX_CHAIN_ITERATIONS = 10


async def _referencing(ctx: RouteContext, ids: list[str]) -> list[str]:
  """`.or(reverses_id.eq.X,reversed_by_id.eq.X,correction_of_id.eq.X, ...)`: the ids of the company's entries that
  point at any of `ids`. A failed read is no rows (the TS read only `data`)."""
  try:
    async with ctx.session.begin_nested():
      rows = (
        await ctx.session.execute(
          text("""
            SELECT id FROM journal_entries
             WHERE company_id = :c
               AND (reverses_id = ANY(CAST(:ids AS uuid[])) OR reversed_by_id = ANY(CAST(:ids AS uuid[]))
                    OR correction_of_id = ANY(CAST(:ids AS uuid[])))
          """),
          {"c": ctx.company_id, "ids": ids},
        )
      ).all()
  except DBAPIError:
    return []
  return [str(r[0]) for r in rows]


@router.get(f"{_PREFIX}/{{entry_id}}/chain", summary="The verifikat and its storno/correction chain", response_model=None)
@with_route_context("bookkeeping.journal_entry.chain")
async def journal_entry_chain(ctx: RouteContext, entry_id: str) -> Response:
  entry = await journal_queries.entry_with_lines(ctx.session, ctx.company_id, entry_id)
  if entry is None:
    return JSONResponse({"error": "Entry not found"}, status_code=404)

  # Insertion-ordered sets (JS Set order).
  visited: dict[str, None] = {entry_id: None}
  to_visit: dict[str, None] = {}
  for fk in (entry["reverses_id"], entry["reversed_by_id"], entry["correction_of_id"]):
    if fk and fk not in visited:
      to_visit[fk] = None
  for rid in await _referencing(ctx, [entry_id]):
    if rid not in visited:
      to_visit[rid] = None

  for _ in range(_MAX_CHAIN_ITERATIONS):
    if not to_visit:
      break
    batch = list(to_visit)
    to_visit.clear()
    for bid in batch:
      visited[bid] = None
    try:
      async with ctx.session.begin_nested():
        batch_entries = (
          (
            await ctx.session.execute(
              text("SELECT id, reverses_id, reversed_by_id, correction_of_id FROM journal_entries WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))"),
              {"c": ctx.company_id, "ids": batch},
            )
          )
          .mappings()
          .all()
        )
    except DBAPIError:
      continue
    for e in batch_entries:
      for fk in (e["reverses_id"], e["reversed_by_id"], e["correction_of_id"]):
        if fk and str(fk) not in visited:
          to_visit[str(fk)] = None
    for rid in await _referencing(ctx, batch):
      if rid not in visited:
        to_visit[rid] = None

  chain_ids = [cid for cid in visited if cid != entry_id]
  chain: list[dict[str, Any]] = []
  if chain_ids:
    try:
      async with ctx.session.begin_nested():
        chain = await journal_queries.entries_with_lines(ctx.session, ctx.company_id, chain_ids, order="created_at ASC")
    except DBAPIError:
      chain = []

  is_last_in_series = False
  if entry["status"] == "posted":
    try:
      async with ctx.session.begin_nested():
        max_number = (
          await ctx.session.execute(
            text("""
              SELECT voucher_number FROM journal_entries
               WHERE company_id = :c AND fiscal_period_id = CAST(:fp AS uuid) AND voucher_series = :s AND status IN ('posted', 'reversed')
               ORDER BY voucher_number DESC NULLS FIRST LIMIT 1
            """),
            {"c": ctx.company_id, "fp": entry["fiscal_period_id"], "s": entry["voucher_series"]},
          )
        ).scalar_one_or_none()
    except DBAPIError:
      max_number = None
    is_last_in_series = max_number is not None and max_number == entry["voucher_number"]

  # Where the page would offer "Radera verifikat", whether the database refuses that delete whatever the user does:
  # an SIE-imported verifikat or the storno of an undone SIE import (PH 212, crm#1438). The page then offers no
  # delete. The reversed original is in the chain already.
  delete_block: str | None = None
  if entry["status"] == "draft" or is_last_in_series:
    original = next((linked for linked in chain if linked["id"] == entry["reverses_id"]), None) if entry["reverses_id"] else None
    # `chain.find` answered undefined when the original is not in it: the guard reads it then.
    delete_block = (
      await voucher_delete_guard.read_sie_delete_block(ctx.session, ctx.company_id, entry, original)
      if original is not None
      else await voucher_delete_guard.read_sie_delete_block(ctx.session, ctx.company_id, entry)
    )

  return JSONResponse({"data": {"entry": entry, "chain": chain, "is_last_in_series": is_last_in_series, "delete_block": delete_block}})


# ── POST /bookkeeping/journal-entries/{id}/commit ────────────────────────────────────────────────────────────


async def _draft_for_commit(ctx: RouteContext, entry_id: str) -> dict[str, Any] | None:
  """`.select('entry_date, description, source_type, lines:journal_entry_lines(account_number, debit_amount,
  credit_amount)').maybeSingle()`, whose error the TS ignored (the commit answers for a draft that is not there)."""
  try:
    async with ctx.session.begin_nested():
      head = (
        (
          await ctx.session.execute(
            text("""
              SELECT id, entry_date, description, source_type FROM journal_entries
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
      draft = pg_row(head)
      del draft["id"]
      return {**draft, "lines": [pg_row(line) for line in lines]}
  except DBAPIError:
    return None


@router.post(f"{_PREFIX}/{{entry_id}}/commit", summary="Commit a draft verifikat", response_model=None)
@with_route_context("bookkeeping.journal-entry.commit", require_write=True, uuid_params={"entry_id": "JOURNAL_ENTRY_NOT_FOUND"})
async def commit_journal_entry(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  # The body is optional (older callers POST none): its one field is the warnings the person confirmed. Malformed
  # JSON is a caller bug: 400.
  acknowledged: list[str] | None = None
  raw_text = (await request.body()).decode("utf-8", errors="replace")
  if raw_text.strip():
    try:
      parsed_json = json_parse(raw_text)
    except (ValueError, RecursionError):
      return error_response_from_code(
        "VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, message_sv="Ogiltig JSON i förfrågan.", message_en="Body is not valid JSON."
      )
    parsed = safe_parse(CommitJournalEntryDraftSchema, parsed_json)
    if not parsed.success:
      assert parsed.error is not None
      issues = [{"code": i.code, **i.params, "path": list(i.path), "message": i.message} for i in parsed.error.issues]
      return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"issues": issues})
    acknowledged = zod_output(parsed.data).get("acknowledged_warnings")

  # A typed draft (the voucher form's "spara som utkast", an agent's or an API draft) meets the same booking-time
  # warnings as a direct posting; drafts other flows generate keep their own checks.
  draft = await _draft_for_commit(ctx, entry_id)
  typed = draft is not None and draft["source_type"] in DASHBOARD_VOUCHER_SOURCE_TYPES
  guard = (
    await voucher_warnings_guard.run_voucher_warnings_guard(
      ctx.session,
      ctx.company_id,
      {"entry_date": draft["entry_date"], "description": draft["description"] or "", "lines": draft["lines"]},
      ctx.log,
      acknowledged=acknowledged,
      exclude_journal_entry_id=entry_id,
    )
    if draft is not None and typed
    else None
  )
  if guard is not None and not guard["ok"]:
    return error_response_from_code(guard["code"], ctx.log, details=guard["details"], request_id=ctx.request_id)

  # Posting port off path (the TS default until bookkeeping.api.18): the plain commit.
  posted = await engine.commit_entry(ctx.session, ctx.company_id, ctx.user.id, entry_id, "user_accept")
  if guard is not None and guard["ok"] and guard["acknowledged"]:
    await voucher_warnings_guard.record_voucher_warnings_acknowledged(
      ctx.session,
      company_id=ctx.company_id,
      user_id=ctx.user.id,
      journal_entry_id=entry_id,
      warnings=guard["acknowledged"],
      door="dashboard_draft_commit",
      log=ctx.log,
    )
  # A posted typed verifikat meets the open bank row it books.
  if draft is not None and typed:
    await voucher_bank_link.link_open_bank_rows_to_voucher(
      ctx.session, ctx.company_id, ctx.user.id, {"journalEntryId": entry_id, "entryDate": draft["entry_date"], "lines": draft["lines"]}, ctx.log
    )
  return JSONResponse({"data": posted})


# ── POST /bookkeeping/journal-entries/{id}/reverse ───────────────────────────────────────────────────────────


class ReverseJournalEntrySchema(ZodModel):
  """z.object({ allow_deep_chain: z.boolean().optional() }).strict()"""

  model_config = {"extra": "forbid"}

  allow_deep_chain: ZBool = OMIT


@router.post(f"{_PREFIX}/{{entry_id}}/reverse", summary="Reverse (storno) a posted verifikat", response_model=None)
@with_route_context("bookkeeping.journal-entry.reverse", require_write=True)
async def reverse_journal_entry(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  allow_deep_chain = False
  raw_text = (await request.body()).decode("utf-8", errors="replace").removeprefix("﻿")
  if js_trim(raw_text):
    try:
      parsed_json = json_parse(raw_text)
    except (ValueError, RecursionError):
      return JSONResponse(
        {"error": {"code": "VALIDATION_ERROR", "message": "Ogiltig JSON i förfrågan.", "message_en": "Body is not valid JSON."}},
        status_code=400,
      )
    parsed = safe_parse(ReverseJournalEntrySchema, parsed_json)
    if not parsed.success:
      assert parsed.error is not None
      return JSONResponse(
        {
          "error": {
            "code": "VALIDATION_ERROR",
            "message": "Ogiltigt fält i förfrågan.",
            "message_en": "Invalid request body.",
            "details": {"issues": [{"field": ".".join(str(p) for p in i.path), "message": i.message} for i in parsed.error.issues]},
          }
        },
        status_code=400,
      )
    allow_deep_chain = parsed.data.allow_deep_chain is True
  # The posting port (bookkeeping.api.18) is off: the TS default, a plain engine storno.
  reversal = await engine.reverse_entry(ctx.session, ctx.company_id, ctx.user.id, entry_id, None, allow_deep_chain=allow_deep_chain)
  # The object the verifikat books, if any: a storno leaves it as it was (an invoice stays open), so the answer names
  # it and its own action.
  owned_by = await voucher_owner.voucher_owner_or_null(ctx.session, ctx.company_id, {"id": entry_id})
  return JSONResponse({"data": reversal, "owned_by": owned_by})


# ── GET /bookkeeping/journal-entries/{id}/retag-log ──────────────────────────────────────────────────────────


@router.get(f"{_PREFIX}/{{entry_id}}/retag-log", summary="The verifikat's dimension retag history", response_model=None)
@with_route_context("bookkeeping.journal_entry.retag_log")
async def retag_log(ctx: RouteContext, entry_id: str) -> Response:
  # An id that is not a uuid names no verifikat: 404 before the query, which Postgres refused with a uuid parse error
  # (answered as a 500).
  if not is_uuid(entry_id):
    return error_response_from_code("JOURNAL_ENTRY_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  try:
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text("""
              SELECT id, line_id, old_dimensions, new_dimensions, actor, reason, created_at FROM dimension_retag_log
               WHERE company_id = :c AND journal_entry_id = CAST(CAST(:id AS text) AS uuid)
               ORDER BY created_at DESC
            """),
            {"c": ctx.company_id, "id": entry_id},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    return JSONResponse({"error": "Kunde inte hämta ändringshistorik"}, status_code=500)
  return JSONResponse({"data": [pg_row(r) for r in rows]})


# ── POST /bookkeeping/journal-entry-lines/{lineId}/retag ─────────────────────────────────────────────────────


@router.post("/bookkeeping/journal-entry-lines/{line_id}/retag", summary="Change the dimension tags of a posted line", response_model=None)
@with_route_context("bookkeeping.journal_entry_line.retag", require_write=True)
async def retag_line(request: Request, ctx: RouteContext, line_id: str) -> Response:
  """Tier-2 retro-tagging: change ONLY the dimension tags on a posted line, through the audited retag (which enforces
  posted status, open period, company lock date, active registry values and writer role, and logs to
  dimension_retag_log before the carve-out UPDATE). Affects internredovisning only, never the verifikat itself."""
  try:
    body = await validate_body(request, RetagLineDimensionsSchema)
  except ValidationFailed as e:
    return e.response

  try:
    async with ctx.session.begin_nested():
      data = await dimensions.retag_line_dimensions(ctx.session, ctx.company_id, line_id, body.dimensions, body.reason, ctx.user.id)
  except Exception as error:
    # Classify by SQLSTATE, not message text: every rule violation is a plain RAISE EXCEPTION (P0001) with a Swedish
    # message, surfaced as 409; the tenant guard raises 42501. Anything else is an infrastructure failure.
    # A DBAPIError carries SQLAlchemy's doc code in .code, so read its SQLSTATE from the driver error.
    code = pg_error_code(error) if isinstance(error, DBAPIError) else getattr(error, "sqlstate", None)
    if code == "P0001":
      return JSONResponse({"error": get_error_message(error)}, status_code=409)
    if code == "42501":
      return JSONResponse({"error": get_error_message(error)}, status_code=403)
    if isinstance(error, DBAPIError) or code is not None:
      message = getattr(error, "message", None) or "Kunde inte ändra dimensioner"
      ctx.log.error("retag_line_dimensions failed", error=message, lineId=line_id)
      return JSONResponse({"error": "Kunde inte ändra dimensioner"}, status_code=500)
    raise
  return JSONResponse({"data": data})


# ── GET / POST /bookkeeping/voucher-gaps ─────────────────────────────────────────────────────────────────────


@router.get("/bookkeeping/voucher-gaps", summary="Voucher-number gaps with their explanations", response_model=None)
@with_route_context("voucher_gaps.list")
async def list_voucher_gaps(request: Request, ctx: RouteContext) -> Response:
  """Gap detection + explanations (BFNAR 2013:2: gaps in voucher sequences must be documented)."""
  try:
    query = validate_query(request.query_params, VoucherGapQuerySchema, log=ctx.log, operation="voucher_gaps.list")
  except ValidationFailed as e:
    return e.response
  fiscal_period_id = str(query.fiscal_period_id)
  voucher_series = query.voucher_series or None

  try:
    async with ctx.session.begin_nested():
      series_rows = (
        await ctx.session.execute(
          text(
            "SELECT voucher_series FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = CAST(:fp AS uuid)"
            + (" AND voucher_series = :s" if voucher_series else "")
          ),
          {"c": ctx.company_id, "fp": fiscal_period_id, **({"s": voucher_series} if voucher_series else {})},
        )
      ).all()
  except DBAPIError as e:
    ctx.log.error("voucher series lookup failed", error=repr(e))
    return JSONResponse({"error": get_error_message(e)}, status_code=500)

  if not series_rows:
    return JSONResponse({"data": {"gaps": [], "totalGaps": 0, "unexplainedGaps": 0}})

  all_gaps: list[dict[str, Any]] = []
  for (series,) in series_rows:
    try:
      gaps = await journal_rpc.detect_voucher_gaps(ctx.session, ctx.company_id, fiscal_period_id, series)
    except journal_rpc.RpcError as e:
      # A failing detection MUST surface: dropping the series would render "no gaps" on a compliance view when the
      # check did not run.
      ctx.log.error("detect_voucher_gaps failed", error=e.message, series=series)
      return JSONResponse({"error": get_error_message(e)}, status_code=500)
    all_gaps.extend({"series": series, "gap_start": g["gap_start"], "gap_end": g["gap_end"], "explanation": None} for g in gaps)

  if all_gaps:
    try:
      async with ctx.session.begin_nested():
        explanations = (
          (
            await ctx.session.execute(
              text("""
                SELECT id, voucher_series, gap_start, gap_end, explanation, user_id, created_at FROM voucher_gap_explanations
                 WHERE company_id = :c AND fiscal_period_id = CAST(:fp AS uuid)
              """),
              {"c": ctx.company_id, "fp": fiscal_period_id},
            )
          )
          .mappings()
          .all()
        )
    except DBAPIError:
      explanations = []
    # new Map(entries): a later row with the same key wins.
    by_key = {f"{e['voucher_series']}:{e['gap_start']}:{e['gap_end']}": pg_row(e) for e in explanations}
    for gap in all_gaps:
      match = by_key.get(f"{gap['series']}:{gap['gap_start']}:{gap['gap_end']}")
      if match:
        gap["explanation"] = {k: match[k] for k in ("id", "explanation", "user_id", "created_at")}

  unexplained = sum(1 for g in all_gaps if not g["explanation"])
  return JSONResponse({"data": {"gaps": all_gaps, "totalGaps": len(all_gaps), "unexplainedGaps": unexplained}})


async def _is_team_admin(ctx: RouteContext) -> bool:
  """The voucher_gap_explanations insert/update policy's role check (migration 20260702093000): the caller is an owner
  or admin of the team that owns the company (team_members, not company_members)."""
  return bool(
    (
      await ctx.session.execute(
        text("""
          SELECT EXISTS (SELECT 1 FROM team_members tm JOIN companies c ON c.team_id = tm.team_id
                          WHERE c.id = :c AND tm.user_id = :u AND tm.role IN ('owner', 'admin'))
        """),
        {"c": ctx.company_id, "u": ctx.user.id},
      )
    ).scalar_one()
  )


@router.post("/bookkeeping/voucher-gaps", summary="Document why a voucher-number gap exists", response_model=None)
@with_route_context("voucher_gaps.explain", require_write=True)
async def explain_voucher_gap(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, SaveGapExplanationSchema, log=ctx.log, operation="voucher_gaps.explain")
  except ValidationFailed as e:
    return e.response

  # What RLS enforced (owner/admin of the company's team): its refusal was 42501.
  if not await _is_team_admin(ctx):
    return JSONResponse({"error": "Only company owners and admins can document gap explanations"}, status_code=403)

  try:
    async with ctx.session.begin_nested():
      row = (
        (
          await ctx.session.execute(
            text("""
              INSERT INTO voucher_gap_explanations (company_id, user_id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation)
              VALUES (:c, :u, CAST(:fp AS uuid), :s, :gs, :ge, :ex)
              ON CONFLICT (company_id, fiscal_period_id, voucher_series, gap_start, gap_end)
              DO UPDATE SET user_id = EXCLUDED.user_id, explanation = EXCLUDED.explanation
              RETURNING *
            """),
            {
              "c": ctx.company_id,
              "u": ctx.user.id,
              "fp": str(body.fiscal_period_id),
              "s": body.voucher_series,
              "gs": body.gap_start,
              "ge": body.gap_end,
              "ex": body.explanation,
            },
          )
        )
        .mappings()
        .one()
      )
  except DBAPIError as e:
    return JSONResponse({"error": get_error_message(e)}, status_code=500)
  return JSONResponse({"data": pg_row(row)})


# ── GET /bookkeeping/voucher-sequences ───────────────────────────────────────────────────────────────────────


@router.get("/bookkeeping/voucher-sequences", summary="The active company's voucher sequences", response_model=None)
@with_route_context("voucher_sequence.list")
async def list_voucher_sequences(ctx: RouteContext) -> Response:
  """Fortknox-only: the voucher_sequences read VoucherSeriesManager made with the browser Supabase client
  (`.select('voucher_series, last_number, fiscal_period_id').eq('company_id', id).order('voucher_series')`), as a
  route over the active company (what RLS scoped the browser read to). A failed read answers [] as the component's
  `data || []` did."""
  try:
    rows = (
      await ctx.session.execute(
        text("""
          SELECT voucher_series, last_number, fiscal_period_id FROM voucher_sequences
          WHERE company_id = :c ORDER BY voucher_series
        """),
        {"c": ctx.company_id},
      )
    ).mappings()
    data = [pg_row(row) for row in rows]
  except DBAPIError as e:
    ctx.log.error("voucher_sequences read failed", error=get_error_message(e))
    data = []
  return JSONResponse({"data": data})


# ── GET /bookkeeping/voucher-sequences/next ──────────────────────────────────────────────────────────────────


@router.get("/bookkeeping/voucher-sequences/next", summary="The next voucher number the entry would get", response_model=None)
@with_route_context("voucher_sequence.next")
async def next_voucher_number(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, VoucherSequenceNextQuerySchema, log=ctx.log, operation="voucher_sequence.next")
  except ValidationFailed as e:
    return e.response
  override_period_id = str(query.period_id) if query.period_id else None
  override_series = query.series or None
  source_type = query.source_type or None
  cash_account_id = str(query.cash_account_id) if query.cash_account_id else None

  # new Date().toISOString(): the UTC date. Vouchers are numbered per fiscal period, so the preview reflects the
  # period of the entry's date (a back-dated payment, say), not today's.
  date = query.date or today_iso_utc()

  try:
    async with ctx.session.begin_nested():
      if override_period_id:
        periods = (
          await ctx.session.execute(
            text("SELECT id FROM fiscal_periods WHERE company_id = :c AND id = CAST(:id AS uuid)"), {"c": ctx.company_id, "id": override_period_id}
          )
        ).all()
      else:
        periods = (
          await ctx.session.execute(
            text("SELECT id FROM fiscal_periods WHERE company_id = :c AND CAST(CAST(:d AS text) AS date) BETWEEN period_start AND period_end"),
            {"c": ctx.company_id, "d": date},
          )
        ).all()
  except DBAPIError as e:
    ctx.log.error("fiscal_periods lookup failed", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)
  if len(periods) > 1:
    # .maybeSingle() on several rows is PostgREST's PGRST116 error.
    ctx.log.error("fiscal_periods lookup failed", error="multiple rows")
    return error_response(_MultipleRows(), ctx.log, request_id=ctx.request_id)
  period_id = str(periods[0][0]) if periods else None

  settings: dict[str, Any] | None = None
  if not override_series:
    try:
      async with ctx.session.begin_nested():
        row = (
          (
            await ctx.session.execute(
              text("SELECT default_voucher_series, default_voucher_series_per_source_type FROM company_settings WHERE company_id = :c"),
              {"c": ctx.company_id},
            )
          )
          .mappings()
          .one_or_none()
        )
    except DBAPIError as e:
      ctx.log.error("company_settings lookup failed", error=repr(e))
      return error_response(e, ctx.log, request_id=ctx.request_id)
    settings = dict(row) if row is not None else None

  # With a source_type, the series resolves exactly as the booking engine does (cash account override, then the
  # per-source-type map, then 'A'), so the preview never disagrees with the verifikat that gets created. The account
  # override only applies to entries booked from bank transactions.
  cash_account_series = (
    await resolve_cash_account_voucher_series(ctx.session, ctx.company_id, cash_account_id)
    if not override_series and cash_account_id and source_type == "bank_transaction"
    else None
  )
  series = (
    override_series
    or cash_account_series
    or (resolve_default_series_for_source(settings, source_type) if source_type else (settings or {}).get("default_voucher_series") or "A")
  )

  if period_id is None:
    return JSONResponse({"data": {"next": None, "series": series, "fiscal_period_id": None}})

  try:
    async with ctx.session.begin_nested():
      last_number = (
        await ctx.session.execute(
          text("SELECT last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = CAST(:fp AS uuid) AND voucher_series = :s"),
          {"c": ctx.company_id, "fp": period_id, "s": series},
        )
      ).scalar_one_or_none()
  except DBAPIError as e:
    ctx.log.error("voucher_sequences lookup failed", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)

  return JSONResponse({"data": {"next": (last_number or 0) + 1, "series": series, "fiscal_period_id": period_id}})


class _MultipleRows(Exception):
  """PostgREST's PGRST116 for `.maybeSingle()` over several rows."""

  code = "PGRST116"
  message = "JSON object requested, multiple (or no) rows returned"

  def __init__(self) -> None:
    super().__init__(self.message)


# ── GET /bookkeeping/no-doc-required ─────────────────────────────────────────────────────────────────────────


@router.get("/bookkeeping/no-doc-required", summary="The verifikat flagged as needing no underlag", response_model=None)
@with_route_context("journal_entry.no_doc_required.list")
async def list_no_doc_required(ctx: RouteContext) -> Response:
  """The client uses this set to exclude exempted entries from the "Saknade underlag" filter and to show a muted
  "no doc needed" indicator instead of the warning triangle. All rows (fetchAllRows paged past the row cap)."""
  rows = (
    await ctx.session.execute(
      text("SELECT journal_entry_id, reason FROM journal_entry_no_doc_required WHERE company_id = :c ORDER BY journal_entry_id ASC"),
      {"c": ctx.company_id},
    )
  ).mappings()
  return JSONResponse({"data": [pg_row(r) for r in rows]})
