"""The verifikat list and create routes and the "Inget underlag krävs" writes (ports of
src/app/api/bookkeeping/journal-entries/route.ts, journal-entries/[id]/no-document-required/route.ts and
no-doc-required/{batch,bulk-missing}/route.ts; bookkeeping.api.02).

The list's query params are hand-parsed with per-param clamping/regex validation, as the TS did; its response shapes
are the legacy `{ data, count }` / `{ error: string }` the verifikat list UI reads.
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

import re
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import (
  journal_queries,
  missing_underlag,
  no_doc_required,
  posting_port,
  underlag_counts,
  verifikat_list_rpc,
  verifikat_search,
  voucher_warnings_guard,
)
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.ledger_business_events import manual_voucher_business_event
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.missing_underlag import MissingUnderlagFilters, MissingUnderlagQueryError
from api.bookkeeping.router import router
from api.bookkeeping.service import bookkeeping_error_response, list_fiscal_period_entries_with_related
from api.common.api_schemas.journal import CreateDashboardJournalEntrySchema
from api.common.db_error import db_error
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZBool, ZodModel, ZString, js_trim, max_len, min_len, refine, regex, trim, uuid, zod_output
from api.reconciliation import voucher_bank_link
from api.reconciliation.limits import MAX_ROWS_PER_REQUEST
from api.reports import vat_settlement_booking

_LIST_FAILED = "Verifikationerna kunde inte hämtas. Försök igen."

# Bound DB work against oversized inputs (compliance A.8.28 / ASVS V1.2.5). The ceiling is what one list response
# carries; the list UI collects "Alla" in chunks of this size (lib/lists/collect-pages).
MAX_LIMIT = MAX_ROWS_PER_REQUEST
MAX_SORT_KEYS = 3
_SORT_TOKEN = re.compile(r"^(date|voucher|total|description)_(asc|desc)$")
_SERIES = re.compile(r"^[A-Z]$")
# JS StrWhiteSpaceChar: what parseInt skips before the digits.
_JS_WS = " \t\n\v\f\r                 　﻿"
_PARSE_INT = re.compile(r"[+-]?[0-9]+")


def js_parse_int(value: str) -> int | None:
  """parseInt(value, 10): leading whitespace skipped, an optional sign, then the decimal digits up to the first
  non-digit; None for NaN."""
  match = _PARSE_INT.match(value.lstrip(_JS_WS))
  return int(match.group(0)) if match else None


def _param(request: Request, name: str) -> str | None:
  values = request.query_params.getlist(name)
  return values[0] if values else None


def _ctx(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


# ── GET /bookkeeping/journal-entries ─────────────────────────────────────────────────────────────────────────


async def _list_response(ctx: RouteContext, data: list[Any], count: int | None, include_counts: bool) -> Response:
  """The verifikat list asks for its rows' underlag counts with the rows (include_counts=true) instead of a second
  request to /documents/counts per page. Best effort: when the count reads fail the counts are left out and the list
  asks the counts route as before."""
  if not include_counts or not data:
    return JSONResponse({"data": data, "count": count})
  try:
    async with ctx.session.begin_nested():
      found = await underlag_counts.count_underlag_for_journal_entries(ctx.session, ctx.company_id, [e["id"] for e in data])
  except DBAPIError as err:
    ctx.log.warning("underlag counts for the verifikat list failed", error=repr(err))
    return JSONResponse({"data": data, "count": count})
  return JSONResponse(
    {"data": data, "count": count, "attachment_counts": found.counts, "invoice_references": found.invoice_references, "no_doc_required": found.no_doc_required}
  )


@router.get("/bookkeeping/journal-entries", summary="The verifikat list", response_model=None)
@with_route_context("bookkeeping.journal_entries.list")
async def list_journal_entries(request: Request, ctx: RouteContext) -> Response:
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  period_id = _param(request, "period_id")
  status = _param(request, "status")
  # Drafts get their own surface in the UI; the committed list excludes them.
  exclude_draft = _param(request, "exclude_draft") == "true"
  # Collapse a correction group to the live correction (a storno with no correction stays visible, #3149).
  collapse_corrections = _param(request, "collapse_corrections") == "true"
  # Hide every makulerad pair, not only corrected groups: each reversed original (Omförd) and each storno, with or
  # without a correction (PH 231). Opt-in; the default stays gapless (#3149). Subsumes collapse_corrections.
  hide_reversed = _param(request, "hide_reversed") == "true"
  raw_limit = js_parse_int(_param(request, "limit") or "50")
  limit = min(max(raw_limit, 1), MAX_LIMIT) if raw_limit is not None else 50
  raw_offset = js_parse_int(_param(request, "offset") or "0")
  offset = raw_offset if raw_offset is not None and raw_offset >= 0 else 0
  date_from = _param(request, "date_from")
  date_to = _param(request, "date_to")
  sort_date = _param(request, "sort_date")
  # A single uppercase letter A-Z; any other value is ignored.
  series_raw = _param(request, "series")
  series_filter = series_raw if series_raw and _SERIES.fullmatch(series_raw) else None
  # Free-text search over the verifikationstext, scoped to the selected period (never widens it).
  search = js_trim(_param(request, "search") or "") or None
  # sort_by: a comma-separated priority list of `${column}_${direction}` tokens; unknown tokens ignored, repeated
  # columns deduped, capped at 3 keys. Amount keys order by the amount the Belopp column shows (crm#1280).
  sort_keys: list[tuple[str, bool]] = []
  for token in (_param(request, "sort_by") or "").split(","):
    m = _SORT_TOKEN.match(js_trim(token))
    if not m:
      continue
    if any(column == m.group(1) for column, _ in sort_keys):
      continue
    sort_keys.append((m.group(1), m.group(2) == "asc"))
    if len(sort_keys) == MAX_SORT_KEYS:
      break
  solo_date_key = sort_keys[0] if len(sort_keys) == 1 and sort_keys[0][0] == "date" else None
  include_related = _param(request, "include_related") != "false"
  missing = _param(request, "missing_underlag") == "true" and status != "draft"
  # What the needle is besides text (verifikat_search): a voucher label, an account number (crm#1847), an amount
  # (only inside a fiscal period) or a bokföringsdatum.
  needle = verifikat_search.read_verifikat_query_search(search, period_id=period_id) if search else None
  # The request's shape on its failure log lines, never the needle itself.
  list_log = log.bind(
    list_query={
      "sort_by": ",".join(f"{c}_{'asc' if a else 'desc'}" for c, a in sort_keys) or None,
      "period": bool(period_id),
      "search": verifikat_search.verifikat_search_readings(needle) if needle else None,
      "offset": offset,
      "limit": limit,
    }
  )
  include_counts = _param(request, "include_counts") == "true"

  def db_failure(err: BaseException, context: str) -> Response:
    # A statement timeout answers 503 TRANSIENT_ERROR (retryable), any other database failure 500.
    return error_response(db_error(err, context), list_log, request_id=ctx.request_id)

  async def page_response(page_ids: list[str], total: int, context: str) -> Response:
    """The rows of a page an RPC resolved to ids, put back in the page's order."""
    if not page_ids:
      return JSONResponse({"data": [], "count": total})
    try:
      async with session.begin_nested():
        rows = await journal_queries.entries_with_lines(session, company_id, page_ids)
    except DBAPIError as err:
      return db_failure(err, context)
    by_id = {r["id"]: r for r in rows}
    return await _list_response(ctx, [by_id[i] for i in page_ids if i in by_id], total, include_counts)

  date_ascending = sort_date == "asc"
  sort_date_param = ("asc" if solo_date_key[1] else "desc") if solo_date_key else ("asc" if sort_date == "asc" else "desc")

  if missing:
    # The missing-underlag predicate spans documents, anchored supplier-invoice references, issued customer invoices
    # and exemptions: list_verifikat_missing_underlag resolves, sorts and pages the set in one statement and returns
    # the page's ids with the full filtered total; only the page's rows are then fetched (crm#1390).
    # collapse_corrections is deliberately not applied: the dashboard badge has no collapse notion.
    try:
      page = await missing_underlag.list_missing_underlag_page(
        session,
        company_id,
        MissingUnderlagFilters(period_id=period_id, series=series_filter, date_from=date_from, date_to=date_to, search=search),
        order=missing_underlag.missing_underlag_order(sort_keys, sort_date),
        limit=limit,
        offset=offset,
      )
    except MissingUnderlagQueryError as err:
      list_log.error("failed to resolve missing-underlag entries", error=str(err), cause=repr(err.cause))
      return JSONResponse({"error": _LIST_FAILED}, status_code=500)
    return await page_response(page.ids, page.total, "Missing-underlag page rows")

  # Non-date and stacked sorts, and search, take the direct query (strict by fiscal_period_id): the include_related
  # query only orders by date. Voucher numbers are series-scoped within a fiscal year (BFL 5 kap 6-7 §§).
  # hide_reversed takes the direct path too: the RPC has no such filter.
  if period_id and include_related and (not sort_keys or solo_date_key) and not search and not hide_reversed:
    try:
      async with session.begin_nested():
        rows = await list_fiscal_period_entries_with_related(
          session,
          company_id,
          period_id,  # type: ignore[arg-type]
          include_related=True,
          status=status,
          date_from=date_from,
          date_to=date_to,
          sort_date=sort_date_param,  # type: ignore[arg-type]
          limit=limit,
          offset=offset,
          exclude_draft=exclude_draft,
          collapse_corrections=collapse_corrections,
          series=series_filter,
        )
    except DBAPIError as err:
      return db_failure(err, "Fiscal period entries")
    return await _list_response(ctx, [entry for entry, _ in rows], int(rows[0][1]) if rows else 0, include_counts)

  if any(column == "total" for column, _ in sort_keys):
    # Sorted by Belopp: the amount is a rule over each verifikat's lines and the company's cash ledgers, so a page
    # needs it for every verifikat in scope. list_verifikat_by_amount applies this direct query's filters one for one,
    # computes the amounts of the matching set in one pass and returns the page's ids in the full sort with the total.
    try:
      async with session.begin_nested():
        result = await verifikat_list_rpc.list_verifikat_by_amount(
          session,
          company_id,
          period_id=period_id or None,
          status=status or None,
          exclude_draft=exclude_draft,
          date_from=date_from or None,
          date_to=date_to or None,
          series=series_filter,
          **verifikat_search.verifikat_search_params(search, needle),
          hide_reversed=hide_reversed,
          # Folded only when not hidden, as in the direct query below.
          collapse_corrections=collapse_corrections and not hide_reversed,
          order=missing_underlag.order_tokens(missing_underlag.missing_underlag_order(sort_keys, sort_date)),
          limit=limit,
          offset=offset,
        )
    except DBAPIError as err:
      return db_failure(err, "Journal entries by amount")
    if not result.get("ok"):
      refusal = Exception(f"Journal entries by amount: refused, {result.get('code') or 'no result'}")
      return error_response(refusal, list_log, request_id=ctx.request_id)
    return await page_response(result.get("ids") or [], int(result.get("total_count") or 0), "Journal entries by amount page rows")

  where = ["company_id = :c"]
  params: dict[str, Any] = {"c": company_id}
  if period_id:
    where.append("fiscal_period_id = CAST(CAST(:period AS text) AS uuid)")
    params["period"] = period_id
  if status:
    where.append("status = :status")
    params["status"] = status
  else:
    where.append("status <> 'cancelled'")
    if exclude_draft:
      where.append("status <> 'draft'")
  if date_from:
    where.append("entry_date >= CAST(CAST(:date_from AS text) AS date)")
    params["date_from"] = date_from
  if date_to:
    where.append("entry_date <= CAST(CAST(:date_to AS text) AS date)")
    params["date_to"] = date_to
  if series_filter:
    where.append("voucher_series = :series")
    params["series"] = series_filter
  if search and needle:
    condition, search_params = verifikat_search.verifikat_search_sql(search, needle)
    where.append(condition)
    params.update(search_params)

  order: list[str] = []
  direction = {True: "ASC", False: "DESC"}
  if sort_keys:
    # An amount key never gets here: the Belopp sort is the RPC above.
    for column, ascending in sort_keys:
      d = direction[ascending]
      match column:
        case "voucher":
          order += [f"voucher_series {d}", f"voucher_number {d}"]
        case "date":
          order.append(f"entry_date {d}")
        case _:
          order.append(f"description {d}")
    last = direction[sort_keys[-1][1]]
    if not any(column == "voucher" for column, _ in sort_keys):
      order += [f"voucher_series {last}", f"voucher_number {last}"]
    order.append(f"id {last}")
  elif sort_date in ("asc", "desc"):
    d = direction[date_ascending]
    order += [f"entry_date {d}", f"voucher_series {d}", f"voucher_number {d}", f"id {d}"]
  else:
    order += ["voucher_series ASC", "voucher_number ASC", "id ASC"]

  try:
    async with session.begin_nested():
      if hide_reversed:
        # Both halves of every makulerad pair, by their own columns; the correction (posted) stays.
        where += ["status <> 'reversed'", "source_type <> 'storno'"]
      elif collapse_corrections:
        # Fold the reversed originals a posted correction replaced, and their stornos, leaving the live correction.
        # A storno with no correction stays visible (#3149): an unlinked storno (reverses_id null) is kept.
        corrected = [
          str(r[0])
          for r in await session.execute(
            text("""
              SELECT DISTINCT correction_of_id FROM journal_entries
               WHERE company_id = :c AND source_type = 'correction' AND status = 'posted' AND correction_of_id IS NOT NULL
            """),
            {"c": company_id},
          )
        ]
        if corrected:
          where.append("NOT (id = ANY(CAST(:corrected AS uuid[])))")
          where.append("(source_type <> 'storno' OR reverses_id IS NULL OR NOT (reverses_id = ANY(CAST(:corrected AS uuid[]))))")
          params["corrected"] = corrected
      clause = " AND ".join(where)
      count = (await session.execute(text(f"SELECT count(*) FROM journal_entries WHERE {clause}"), params)).scalar_one()
      headers = (
        (
          await session.execute(
            text(f"SELECT * FROM journal_entries WHERE {clause} ORDER BY {', '.join(order)} LIMIT :limit OFFSET :offset"),
            {**params, "limit": limit, "offset": offset},
          )
        )
        .mappings()
        .all()
      )
      data = await journal_queries.with_lines(session, headers)
  except DBAPIError as err:
    return db_failure(err, "Journal entries")
  return await _list_response(ctx, data, count, include_counts)


# ── POST /bookkeeping/journal-entries ────────────────────────────────────────────────────────────────────────


@router.post("/bookkeeping/journal-entries", summary="Create a verifikat (or a draft with ?as_draft=true)", response_model=None)
@with_route_context("bookkeeping.journal_entries.create", require_write=True)
async def create_journal_entry(request: Request, ctx: RouteContext) -> Response:
  """source_type is limited to what the dashboard's own forms author (CreateDashboardJournalEntrySchema): a
  caller-chosen label must not claim an engine-owned exemption."""
  try:
    body = zod_output(await validate_body(request, CreateDashboardJournalEntrySchema))
  except ValidationFailed as e:
    return e.response
  acknowledged_warnings = body.pop("acknowledged_warnings", None)
  vat_settlement_period = body.pop("vat_settlement_period", None)
  no_document_required = body.pop("no_document_required", None)
  as_draft = _param(request, "as_draft") == "true"

  # A reviewed momsredovisning (the Moms page sends its period) passes the same gates as the v1 and MCP booking: a
  # period already settled refuses, and the verifikat is keyed on the period, so a second settlement racing this one
  # from any door fails at the draft insert (accounted#58). A VAT template applied in the plain form names no period
  # and books as before.
  settlement_ctx = _ctx(ctx)
  settlement_source_id: str | None = None
  if body.get("source_type") == "vat_settlement" and vat_settlement_period:
    gate = await vat_settlement_booking.gate_reviewed_vat_settlement(settlement_ctx, vat_settlement_period)
    if not gate["ok"]:
      return error_response_from_code(gate["code"], ctx.log, details=gate.get("details"), request_id=ctx.request_id)
    settlement_source_id = gate["sourceId"]
    body = {**body, "source_id": gate["sourceId"]}

  # Booking-time warnings on typed lines: a draft is checked when it is committed, a posting now.
  guard = (
    None
    if as_draft
    else await voucher_warnings_guard.run_voucher_warnings_guard(ctx.session, ctx.company_id, body, ctx.log, acknowledged=acknowledged_warnings)  # type: ignore[arg-type]
  )
  if guard is not None and not guard["ok"]:
    return error_response_from_code(guard["code"], ctx.log, details=guard["details"], request_id=ctx.request_id)

  # Posting port (step 2i): the engine gets the body unchanged and, while POSTING_EVENTS is on, the voucher's event (the
  # kind its source type names, user_created) is linked to the draft before a number is drawn. A draft records its event
  # now; its later commit records nothing.
  def event() -> dict[str, Any]:
    return manual_voucher_business_event(source_type=body.get("source_type"), entry_date=body["entry_date"], link_basis=link_basis_columns("user_created"))

  try:
    if as_draft:
      entry = await posting_port.draft_journal_entry(ctx.session, ctx.company_id, ctx.user.id, event=event, input_=body)
    else:
      entry = await posting_port.post_journal_entry(ctx.session, ctx.company_id, ctx.user.id, event=event, input_=body)
    if guard is not None and guard["ok"] and guard["acknowledged"]:
      await voucher_warnings_guard.record_voucher_warnings_acknowledged(
        ctx.session,
        company_id=ctx.company_id,
        user_id=ctx.user.id,
        journal_entry_id=entry["id"],
        warnings=guard["acknowledged"],
        door="dashboard_voucher",
        log=ctx.log,
      )
    # A posted typed verifikat meets the open bank row it books; a draft does when it is committed.
    if not as_draft:
      await voucher_bank_link.link_open_bank_rows_to_voucher(
        ctx.session, ctx.company_id, ctx.user.id, {"journal_entry_id": entry.get("id"), "entry_date": body["entry_date"], "lines": body["lines"]}, ctx.log
      )
    # "Inget underlag krävs" chosen in the form: marked on the verifikat just posted, answered beside it. The
    # verifikat stands either way, so a mark that failed is no_document_required: false next to the entry, never a
    # failed booking the form would send again.
    if not as_draft and no_document_required is not None:
      marked = await _mark_posted_no_document_required(_ctx(ctx), entry["id"], no_document_required.get("reason") or None)
      return JSONResponse({"data": entry, "no_document_required": marked})
    return JSONResponse({"data": entry})
  except Exception as err:
    if settlement_source_id:
      race_lost = await vat_settlement_booking.reviewed_vat_settlement_race_lost(settlement_ctx, err, settlement_source_id)
      if race_lost:
        return error_response_from_code(race_lost["code"], ctx.log, details=race_lost.get("details"), request_id=ctx.request_id)
    typed = bookkeeping_error_response(err)
    if typed is not None:
      return typed
    # Untyped errors map to Swedish: the raw message is logged and never reaches the user verbatim (#337).
    ctx.log.error("failed to create journal entry", error=repr(err))
    return JSONResponse({"error": get_error_message(err, context="journal_entry")}, status_code=400)


async def _mark_posted_no_document_required(ctx: OperationContext, journal_entry_id: str, reason: str | None) -> bool:
  """markPostedNoDocumentRequired: mark a verifikat this request has posted "Inget underlag krävs" through the same
  function as POST /journal-entries/{id}/no-document-required. True when the mark is stored; a refusal or a raise is
  logged and answered False, never raised: the verifikat is already posted."""
  try:
    outcome = await no_doc_required.set_no_document_required(ctx, journal_entry_id, reason)
  except Exception as err:
    ctx.log.error("posted verifikat could not be marked no-document-required", error=repr(err), journal_entry_id=journal_entry_id)
    return False
  if outcome.ok:
    return True
  ctx.log.error("posted verifikat could not be marked no-document-required", journal_entry_id=journal_entry_id, code=outcome.code)
  return False


# ── POST / DELETE /bookkeeping/journal-entries/{id}/no-document-required ─────────────────────────────────────


class SetNoDocSchema(ZodModel):
  reason: Annotated[ZString, trim(), max_len(200)] | None = OMIT


@router.post("/bookkeeping/journal-entries/{entry_id}/no-document-required", summary='Mark a verifikat "Inget underlag krävs"', response_model=None)
@with_route_context("bookkeeping.journal_entry.no_doc_required.set", require_write=True)
async def set_no_document_required(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  try:
    body = await validate_body(request, SetNoDocSchema)
  except ValidationFailed as e:
    return e.response
  outcome = await no_doc_required.set_no_document_required(_ctx(ctx), entry_id, body.reason)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": {"exempted": True}})


@router.delete("/bookkeeping/journal-entries/{entry_id}/no-document-required", summary='Clear "Inget underlag krävs"', response_model=None)
@with_route_context("bookkeeping.journal_entry.no_doc_required.unset", require_write=True)
async def clear_no_document_required(ctx: RouteContext, entry_id: str) -> Response:
  outcome = await no_doc_required.clear_no_document_required(_ctx(ctx), entry_id)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": {"exempted": False}})


# ── POST /bookkeeping/no-doc-required/batch ──────────────────────────────────────────────────────────────────


class BatchNoDocSchema(ZodModel):
  journal_entry_ids: Annotated[list[Annotated[ZString, uuid()]], min_len(1), max_len(no_doc_required.NO_DOC_BATCH_MAX)]
  reason: Annotated[ZString, trim(), max_len(200)] | None = OMIT


@router.post("/bookkeeping/no-doc-required/batch", summary='Mark many posted verifikat "Inget underlag krävs"', response_model=None)
@with_route_context("journal_entry.batch_no_document_required", require_write=True)
async def batch_no_document_required(request: Request, ctx: RouteContext) -> Response:
  """Lets the user clear many entries (e.g. historical SIE imports) out of "saknade underlag" in one action. Only
  posted, document-requiring entries of this company are marked (defense in depth)."""
  try:
    body = await validate_body(request, BatchNoDocSchema)
  except ValidationFailed as e:
    return e.response
  outcome = await no_doc_required.batch_set_no_document_required(_ctx(ctx), body.journal_entry_ids, body.reason)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": {"exempted": outcome.data["exempted"]}})


# ── POST /bookkeeping/no-doc-required/bulk-missing ───────────────────────────────────────────────────────────


def _is_iso_date(value: str) -> bool:
  """A real calendar date in YYYY-MM-DD form (rejects 9999-99-99 and 2026-02-30). Years 0000-0099 are rejected too:
  the TS built Date.UTC(y, ...), which maps 0-99 to 1900+y, so its getUTCFullYear() === y check failed for them."""
  if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value, re.ASCII) or int(value[:4]) < 100:
    return False
  try:
    datetime(int(value[:4]), int(value[5:7]), int(value[8:]), tzinfo=UTC)
  except ValueError:
    return False
  return True


_ISO_DATE = refine(_is_iso_date, "Ogiltigt datum (förväntat YYYY-MM-DD)")


class BulkMissingSchema(ZodModel):
  period_id: Annotated[ZString, uuid()] | None = OMIT
  series: Annotated[ZString, regex(r"^[A-Z]$")] | None = OMIT
  date_from: Annotated[ZString, _ISO_DATE] | None = OMIT
  date_to: Annotated[ZString, _ISO_DATE] | None = OMIT
  search: Annotated[ZString, max_len(200)] | None = OMIT
  reason: Annotated[ZString, trim(), max_len(200)] | None = OMIT
  # Only count the matching verifikat (no writes), so the UI can confirm the scope first.
  dry_run: ZBool = OMIT


@router.post("/bookkeeping/no-doc-required/bulk-missing", summary='Mark every matching verifikat without underlag "Inget underlag krävs"', response_model=None)
@with_route_context("journal_entry.bulk_missing_no_document_required", require_write=True)
async def bulk_missing_no_document_required(request: Request, ctx: RouteContext) -> Response:
  """Every posted, document-requiring verifikat that lacks an underlag AND matches the list filters (period, series,
  date, search), across all pages, in one action: the remedy for thousands of saknade underlag after a migration.
  The predicate is the list_verifikat_missing_underlag RPC's, shared with the list's missing_underlag filter. A dry run
  reads only the total; marking reads the ids a page of 1,000 at a time (crm#1390)."""
  try:
    body = await validate_body(request, BulkMissingSchema)
  except ValidationFailed as e:
    return e.response
  filters = MissingUnderlagFilters(period_id=body.period_id, series=body.series, date_from=body.date_from, date_to=body.date_to, search=body.search)
  try:
    if body.dry_run:
      page = await missing_underlag.list_missing_underlag_page(ctx.session, ctx.company_id, filters, limit=1)
      return JSONResponse({"data": {"count": page.total}})
    missing_ids = await missing_underlag.list_all_missing_underlag_ids(ctx.session, ctx.company_id, filters)
  except MissingUnderlagQueryError as err:
    ctx.log.error("failed to resolve missing-underlag entries", error=str(err), cause=repr(err.cause))
    return JSONResponse({"error": err.user_message}, status_code=400)
  if not missing_ids:
    return JSONResponse({"data": {"exempted": 0}})
  exempted = await no_doc_required.mark_entries_no_doc_required(ctx.session, ctx.company_id, ctx.user.id, missing_ids, body.reason)
  return JSONResponse({"data": {"exempted": exempted}})
