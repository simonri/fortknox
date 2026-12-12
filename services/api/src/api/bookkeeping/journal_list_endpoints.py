"""The verifikat list and create routes and the "Inget underlag krävs" writes (ports of
src/app/api/bookkeeping/journal-entries/route.ts, journal-entries/[id]/no-document-required/route.ts and
no-doc-required/{batch,bulk-missing}/route.ts; bookkeeping.api.02).

The list's query params are hand-parsed with per-param clamping/regex validation, as the TS did; its response shapes
are the legacy `{ data, count }` / `{ error: string }` the verifikat list UI reads.
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

import functools
import re
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import engine, journal_queries, missing_underlag, no_doc_required
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.missing_underlag import MissingUnderlagFilters, MissingUnderlagQueryError, total_amount_sql
from api.bookkeeping.router import router
from api.bookkeeping.service import bookkeeping_error_response, list_fiscal_period_entries_with_related
from api.bookkeeping.voucher_series_resolver import parse_voucher
from api.common.api_schemas.journal import CreateDashboardJournalEntrySchema
from api.common.error_messages import get_error_message
from api.common.js_json import utf16_sort_key
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZBool, ZodModel, ZString, js_trim, max_len, min_len, refine, regex, trim, uuid, zod_output
from api.invoices import service as invoicing
from api.reconciliation import voucher_bank_link

_LIST_FAILED = "Verifikationerna kunde inte hämtas. Försök igen."

# Bound DB work against oversized inputs (compliance A.8.28 / ASVS V1.2.5); the UI's "Alla" page size sends a large
# limit, capped here.
MAX_LIMIT = 100000
MAX_SORT_KEYS = 3
_SORT_TOKEN = re.compile(r"^(date|voucher|total|description)_(asc|desc)$")
_SERIES = re.compile(r"^[A-Z]$")
# JS StrWhiteSpaceChar: what parseInt skips before the digits.
_JS_WS = " \t\n\v\f\r                 　﻿"
_PARSE_INT = re.compile(r"[+-]?[0-9]+")
_TOTAL = total_amount_sql("journal_entries")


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


def _cmp(a: Any, b: Any) -> int:
  return -1 if a < b else 1 if a > b else 0


def _compare_voucher(a: dict[str, Any], b: dict[str, Any]) -> int:
  series_a, series_b = a.get("voucher_series") or "", b.get("voucher_series") or ""
  if series_a != series_b:
    return _cmp(utf16_sort_key(series_a), utf16_sort_key(series_b))
  return _cmp(a.get("voucher_number") or 0, b.get("voucher_number") or 0)


def _compare_by(column: str, a: dict[str, Any], b: dict[str, Any]) -> int:
  match column:
    case "date":
      return _cmp(a.get("entry_date") or "", b.get("entry_date") or "")
    case "voucher":
      return _compare_voucher(a, b)
    case "total":
      return _cmp(a.get("total_amount") or 0, b.get("total_amount") or 0)
    case _:
      return _cmp(utf16_sort_key(a.get("description") or ""), utf16_sort_key(b.get("description") or ""))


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
  # columns deduped, capped at 3 keys.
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

  date_ascending = sort_date == "asc"
  sort_date_param = ("asc" if solo_date_key[1] else "desc") if solo_date_key else ("asc" if sort_date == "asc" else "desc")

  if missing:
    # The missing-underlag predicate spans three tables, so the FULL missing set is resolved by the shared helper
    # (the bulk route's), sorted with the active sort stack, paged, and only the page's rows fetched. count is the
    # full filtered total. collapse_corrections is deliberately not applied: the dashboard badge has no collapse.
    try:
      entries = await missing_underlag.resolve_missing_underlag_entries(
        session,
        company_id,
        MissingUnderlagFilters(period_id=period_id, series=series_filter, date_from=date_from, date_to=date_to, search=search),
      )
    except MissingUnderlagQueryError as err:
      log.error("failed to resolve missing-underlag entries", error=str(err), cause=repr(err.cause))
      return JSONResponse({"error": _LIST_FAILED}, status_code=500)

    keys = sort_keys if sort_keys else [("date", date_ascending)] if sort_date in ("asc", "desc") else []
    last_ascending = keys[-1][1] if keys else True

    def compare(a: dict[str, Any], b: dict[str, Any]) -> int:
      for column, ascending in keys:
        c = _compare_by(column, a, b)
        if c != 0:
          return c if ascending else -c
      if not any(column == "voucher" for column, _ in keys):
        c = _compare_voucher(a, b)
        if c != 0:
          return c if last_ascending else -c
      c = _cmp(a["id"], b["id"])
      return c if last_ascending else -c

    ordered = sorted(entries, key=functools.cmp_to_key(compare))
    total = len(ordered)
    page_ids = [e["id"] for e in ordered[offset : offset + limit]]
    if not page_ids:
      return JSONResponse({"data": [], "count": total})
    try:
      async with session.begin_nested():
        rows = await journal_queries.entries_with_lines(session, company_id, page_ids)
    except DBAPIError as e:
      log.error("failed to fetch missing-underlag page rows", error=repr(e))
      return JSONResponse({"error": _LIST_FAILED}, status_code=500)
    by_id = {r["id"]: r for r in rows}
    return JSONResponse({"data": [by_id[i] for i in page_ids if i in by_id], "count": total})

  # Non-date and stacked sorts, and search, take the direct query (strict by fiscal_period_id): the include_related
  # query only orders by date. Voucher numbers are series-scoped within a fiscal year (BFL 5 kap 6-7 §§).
  if period_id and include_related and (not sort_keys or solo_date_key) and not search:
    try:
      async with session.begin_nested():
        page = await list_fiscal_period_entries_with_related(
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
    except DBAPIError as e:
      log.error("failed to list fiscal period entries via RPC", error=repr(e))
      return JSONResponse({"error": _LIST_FAILED}, status_code=500)
    return JSONResponse({"data": [entry for entry, _ in page], "count": int(page[0][1]) if page else 0})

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
  if search:
    # Wildcards escaped and the needle capped (escapeLikePattern). A label-shaped needle ("A209") also matches the
    # voucher's own series+number.
    params["needle"] = f"%{invoicing.escape_like_pattern(search)}%"
    voucher = parse_voucher(search)
    if voucher:
      where.append("(description ILIKE :needle OR (voucher_series = :vs AND voucher_number = :vn))")
      params["vs"], params["vn"] = voucher
    else:
      where.append("description ILIKE :needle")

  order: list[str] = []
  direction = {True: "ASC", False: "DESC"}
  if sort_keys:
    for column, ascending in sort_keys:
      d = direction[ascending]
      match column:
        case "voucher":
          order += [f"voucher_series {d}", f"voucher_number {d}"]
        case "date":
          order.append(f"entry_date {d}")
        case "total":
          order.append(f"{_TOTAL} {d}")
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
      if collapse_corrections:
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
  except DBAPIError as e:
    log.error("failed to list journal entries", error=repr(e))
    return JSONResponse({"error": _LIST_FAILED}, status_code=500)
  return JSONResponse({"data": data, "count": count})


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
  # "Inget underlag krävs" chosen in the form is the route's, never the engine's (ported early by bookkeeping.delta.04
  # part 1 from route.ts; the rest of the head handler is that chunk's route row).
  no_document_required = body.pop("no_document_required", None)
  as_draft = _param(request, "as_draft") == "true"
  try:
    if as_draft:
      entry = await engine.create_draft_entry(ctx.session, ctx.company_id, ctx.user.id, body)
    else:
      entry = await engine.create_journal_entry(ctx.session, ctx.company_id, ctx.user.id, body)
  except Exception as err:
    typed = bookkeeping_error_response(err)
    if typed is not None:
      return typed
    # Untyped errors map to Swedish: the raw message is logged and never reaches the user verbatim (#337).
    ctx.log.error("failed to create journal entry", error=repr(err))
    return JSONResponse({"error": get_error_message(err, context="journal_entry")}, status_code=400)
  # A posted typed verifikat meets the open bank row it books; a draft does when it is committed.
  if not as_draft:
    await voucher_bank_link.link_open_bank_rows_to_voucher(
      ctx.session, ctx.company_id, ctx.user.id, {"journalEntryId": entry.get("id"), "entryDate": body["entry_date"], "lines": body["lines"]}, ctx.log
    )
  # "Inget underlag krävs" chosen in the form: marked on the verifikat just posted, answered beside it. The verifikat
  # stands either way, so a mark that failed is no_document_required: false next to the entry, never a failed booking
  # the form would send again.
  if not as_draft and no_document_required is not None:
    marked = await _mark_posted_no_document_required(_ctx(ctx), entry["id"], no_document_required.get("reason") or None)
    return JSONResponse({"data": entry, "no_document_required": marked})
  return JSONResponse({"data": entry})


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
  The predicate is resolve_missing_underlag_entries, shared with the list's missing_underlag filter."""
  try:
    body = await validate_body(request, BulkMissingSchema)
  except ValidationFailed as e:
    return e.response
  try:
    # No sorting here, so skip the per-row total_amount on what can be a full post-import candidate scan.
    entries = await missing_underlag.resolve_missing_underlag_entries(
      ctx.session,
      ctx.company_id,
      MissingUnderlagFilters(period_id=body.period_id, series=body.series, date_from=body.date_from, date_to=body.date_to, search=body.search),
      id_only=True,
    )
  except MissingUnderlagQueryError as err:
    ctx.log.error("failed to resolve missing-underlag entries", error=str(err), cause=repr(err.cause))
    return JSONResponse({"error": err.user_message}, status_code=400)
  missing_ids = [e["id"] for e in entries]
  if body.dry_run:
    return JSONResponse({"data": {"count": len(missing_ids)}})
  if not missing_ids:
    return JSONResponse({"data": {"exempted": 0}})
  exempted = await no_doc_required.mark_entries_no_doc_required(ctx.session, ctx.company_id, ctx.user.id, missing_ids, body.reason)
  return JSONResponse({"data": {"exempted": exempted}})
