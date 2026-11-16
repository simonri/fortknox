"""Dimension routes (ports of src/app/api/dimensions/**, ledger.api.01):

  GET    /dimensions                              the registry with nested values (seeds the system dims 1 and 6)
  POST   /dimensions                              create a custom dimension
  PATCH  /dimensions/{id}                         rename / archive / reorder
  DELETE /dimensions/{id}                         remove a custom dimension nobody has booked on
  POST   /dimensions/{id}/values                  create a value (SIE #OBJEKT)
  PATCH  /dimensions/{id}/values/{value_id}       update a value (code is immutable)
  DELETE /dimensions/{id}/values/{value_id}       delete an unreferenced value
  POST   /dimensions/import-existing              register the codes already on journal lines
  GET    /dimensions/rules                        the account dimension rules (?account_number)
  POST   /dimensions/rules                        create a rule
  PATCH  /dimensions/rules/{id}                   update a rule
  DELETE /dimensions/rules/{id}                   remove a rule
  POST   /dimensions/tagging/apply                bulk retag of posted lines
  GET    /dimensions/tagging/lines                posted vouchers with their complete line sets

dimensions_enabled is deliberately NOT enforced here: it is a UI-visibility flag only. Agents, MCP and the SIE import
operate on the registry regardless; the security boundary is the company scope. Accounted's ensureInitialized() calls
have no counterpart: event handlers register at import (PLAN 4.5).
"""

from collections import defaultdict
from datetime import date
from typing import Any

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import DBAPIError
from sqlalchemy.types import Uuid
from starlette.responses import Response

from api.accounts.ops import LedgerOperationContext, OperationOutcome, attempt, db_message, sqlstate
from api.agent import service as operations
from api.common.api_schemas.journal import (
  CreateAccountDimensionRuleSchema,
  CreateDimensionSchema,
  CreateDimensionValueSchema,
  ListDimensionRulesQuerySchema,
  UpdateAccountDimensionRuleSchema,
  UpdateDimensionSchema,
  UpdateDimensionValueSchema,
)
from api.common.api_schemas.tail import DimensionTaggingApplySchema, DimensionTaggingLinesQuerySchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import zod_output
from api.dimensions import registry_service as registry
from api.dimensions import rules_service as rules
from api.dimensions.import_existing import import_existing_dimension_codes
from api.dimensions.retag_service import retag_lines
from api.invoices import service as invoices

router = APIRouter(tags=["dimensions"])


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


def _op_ctx(ctx: RouteContext, log: Any = None) -> LedgerOperationContext:
  return LedgerOperationContext(session=ctx.session, company_id=ctx.company_id, log=log or ctx.log, user_id=ctx.user.id)


def _failure(outcome: OperationOutcome, log: Any, ctx: RouteContext) -> Response:
  return operations.session_failure_response(outcome, log, ctx.request_id)


# ── the registry ─────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/dimensions", summary="The dimension registry with nested values", response_model=None)
@with_route_context("dimension.list")
async def list_dimensions(ctx: RouteContext) -> Response:
  """200 {dimensions: [{id, sie_dim_no, name, parent_sie_dim_no, resets_annually, is_system, is_active, sort_order,
  values: [{id, code, name, is_active, start_date, end_date}]}]}, dimensions by sort_order, values by code."""
  outcome = await registry.list_dimensions(_op_ctx(ctx))
  if not outcome.ok:
    return _failure(outcome, ctx.log, ctx)
  if outcome.dry_run:
    return _json(outcome.preview)
  return _json({"dimensions": outcome.data["dimensions"]})


@router.post("/dimensions", summary="Create a custom dimension", response_model=None)
@with_route_context("dimension.create", require_write=True)
async def create_dimension(request: Request, ctx: RouteContext) -> Response:
  """The next free number from 20 when none is given; an explicit number must be unused; a parent must exist."""
  try:
    body = zod_output(await validate_body(request, CreateDimensionSchema))
  except ValidationFailed as failed:
    return failed.response
  outcome = await registry.create_dimension(_op_ctx(ctx), body)
  if not outcome.ok:
    return _failure(outcome, ctx.log, ctx)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": {"dimension": outcome.data["dimension"]}}, 201)


@router.patch("/dimensions/{dimension_id}", summary="Update a dimension", response_model=None)
@with_route_context("dimension.update", require_write=True)
async def update_dimension(request: Request, ctx: RouteContext, dimension_id: str) -> Response:
  """Renaming a system dimension (1 Kostnadsställe, 6 Projekt) is DIMENSION_SYSTEM_RENAME; archiving and reordering
  it are allowed. sie_dim_no and is_system are immutable (enforce_dimension_registry_guards) and not accepted."""
  op_log = ctx.log.bind(dimensionId=dimension_id)
  try:
    body = zod_output(await validate_body(request, UpdateDimensionSchema, log=op_log, operation="dimension.update"))
  except ValidationFailed as failed:
    return failed.response
  outcome = await registry.update_dimension(_op_ctx(ctx, op_log), dimension_id, body)
  if not outcome.ok:
    return _failure(outcome, op_log, ctx)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": outcome.data})


@router.delete("/dimensions/{dimension_id}", summary="Delete a custom dimension", response_model=None)
@with_route_context("dimension.delete", require_write=True)
async def delete_dimension(ctx: RouteContext, dimension_id: str) -> Response:
  """A system dimension is DIMENSION_SYSTEM_DELETE before the database is asked. A custom dimension tagged on any
  posted or reversed line is refused by the registry guard, whose message names it (409 DIMENSION_REFERENCED)."""
  op_log = ctx.log.bind(dimensionId=dimension_id)
  outcome = await registry.delete_dimension(_op_ctx(ctx, op_log), dimension_id)
  if not outcome.ok:
    return _failure(outcome, op_log, ctx)
  return _json({"success": True})


# ── values ───────────────────────────────────────────────────────────────────────────────────────────────────


@router.post("/dimensions/{dimension_id}/values", summary="Create a dimension value", response_model=None)
@with_route_context("dimension.value.create", require_write=True)
async def create_dimension_value(request: Request, ctx: RouteContext, dimension_id: str) -> Response:
  """Codes follow the strict Fortnox format for user-created values; a duplicate code within the dimension is 409
  DIMENSION_VALUE_DUPLICATE_CODE. `code` is immutable after creation."""
  op_log = ctx.log.bind(dimensionId=dimension_id)
  try:
    body = zod_output(await validate_body(request, CreateDimensionValueSchema, log=op_log, operation="dimension.value.create"))
  except ValidationFailed as failed:
    return failed.response
  outcome = await registry.create_dimension_value(_op_ctx(ctx, op_log), dimension_id, body)
  if not outcome.ok:
    return _failure(outcome, op_log, ctx)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": outcome.data})


@router.patch("/dimensions/{dimension_id}/values/{value_id}", summary="Update a dimension value", response_model=None)
@with_route_context("dimension.value.update", require_write=True)
async def update_dimension_value(request: Request, ctx: RouteContext, dimension_id: str, value_id: str) -> Response:
  """name / is_active / start_date / end_date; `code` is deliberately absent: renaming it would orphan every line
  tagged with it."""
  op_log = ctx.log.bind(dimensionId=dimension_id, valueId=value_id)
  try:
    body = zod_output(await validate_body(request, UpdateDimensionValueSchema, log=op_log, operation="dimension.value.update"))
  except ValidationFailed as failed:
    return failed.response

  # Value dates only make sense on accumulating dimensions (projekt-style ranges). When the request carries an actual
  # date (an explicit null clears, always allowed), the parent's resets_annually decides.
  if body.get("start_date") is not None or body.get("end_date") is not None:
    dim = await attempt(ctx.session, "SELECT id, resets_annually FROM dimensions WHERE id = :id AND company_id = :c", {"id": dimension_id, "c": ctx.company_id})
    if dim.error is not None:
      op_log.error("dimension fetch failed", error=str(dim.error))
      return error_response(dim.error, op_log, request_id=ctx.request_id)
    if not dim.first:
      return error_response_from_code("DIMENSION_NOT_FOUND", op_log, request_id=ctx.request_id)
    if dim.first["resets_annually"]:
      return error_response_from_code("DIMENSION_VALUE_DATES_NOT_ALLOWED", op_log, request_id=ctx.request_id)

  # Sparse update: only the fields the caller sent.
  update_data = {key: body[key] for key in ("name", "is_active", "start_date", "end_date") if key in body}
  for key in ("start_date", "end_date"):
    if update_data.get(key) is not None:
      update_data[key] = date.fromisoformat(update_data[key])
  assignments = ", ".join(f"{key} = :{key}" for key in update_data) or "id = id"
  updated = await attempt(
    ctx.session,
    f"""
      UPDATE dimension_values SET {assignments}
      WHERE id = :value_id AND dimension_id = :id AND company_id = :c
      RETURNING id, dimension_id, code, name, is_active, start_date, end_date
    """,
    {**update_data, "value_id": value_id, "id": dimension_id, "c": ctx.company_id},
  )
  if updated.error is not None:
    op_log.error("dimension value update failed", error=str(updated.error))
    return error_response_from_code("DIMENSION_VALUE_UPDATE_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(updated.error)})
  # Zero rows (PostgREST's PGRST116 on .single()).
  if not updated.first:
    return error_response_from_code("DIMENSION_VALUE_NOT_FOUND", op_log, request_id=ctx.request_id)
  return _json({"data": updated.first})


@router.delete("/dimensions/{dimension_id}/values/{value_id}", summary="Delete an unreferenced dimension value", response_model=None)
@with_route_context("dimension.value.delete", require_write=True)
async def delete_dimension_value(ctx: RouteContext, dimension_id: str, value_id: str) -> Response:
  """A value referenced by posted or reversed lines is refused by the retention trigger
  (enforce_dimension_value_retention, BFL's 7-year philosophy); its Swedish message is surfaced verbatim as 409
  DIMENSION_VALUE_REFERENCED so the register can toast it and offer archiving instead."""
  op_log = ctx.log.bind(dimensionId=dimension_id, valueId=value_id)
  deleted = await attempt(
    ctx.session,
    "DELETE FROM dimension_values WHERE id = :value_id AND dimension_id = :id AND company_id = :c RETURNING id",
    {"value_id": value_id, "id": dimension_id, "c": ctx.company_id},
  )
  if deleted.error is not None:
    # P0001 = plpgsql RAISE EXCEPTION: the retention trigger refusing the delete.
    if sqlstate(deleted.error) == "P0001":
      return error_response_from_code("DIMENSION_VALUE_REFERENCED", op_log, request_id=ctx.request_id, message_sv=db_message(deleted.error))
    op_log.error("dimension value delete failed", error=str(deleted.error))
    return error_response_from_code("DIMENSION_VALUE_DELETE_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(deleted.error)})
  if not deleted.rows:
    return error_response_from_code("DIMENSION_VALUE_NOT_FOUND", op_log, request_id=ctx.request_id)
  return _json({"success": True})


@router.post("/dimensions/import-existing", summary="Register the dimension codes already on journal lines", response_model=None)
@with_route_context("dimension.import_existing", require_write=True)
async def import_existing(ctx: RouteContext) -> Response:
  """200 {created}: the dimension_values rows created (archived, named by their code). Idempotent."""
  outcome = await import_existing_dimension_codes(_op_ctx(ctx))
  if not outcome.ok:
    return _failure(outcome, ctx.log, ctx)
  if outcome.dry_run:
    return _json(outcome.preview)
  return _json({"created": outcome.data["created"]})


# ── account dimension rules ──────────────────────────────────────────────────────────────────────────────────


@router.get("/dimensions/rules", summary="The account dimension rules", response_model=None)
@with_route_context("dimension.rules.list")
async def list_rules(request: Request, ctx: RouteContext) -> Response:
  """'required' blocks posting on the account without a value for the dimension, 'default' pre-fills at draft
  creation, 'fixed' always applies. Opt-in by construction: zero rules means the engine behaves as before."""
  try:
    query = validate_query(request.query_params, ListDimensionRulesQuerySchema, log=ctx.log, operation="dimension.rules.list")
  except ValidationFailed as failed:
    return failed.response
  outcome = await rules.list_account_dimension_rules(_op_ctx(ctx), query.account_number)
  if not outcome.ok:
    return _failure(outcome, ctx.log, ctx)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": {"rules": outcome.data["rules"]}})


@router.post("/dimensions/rules", summary="Create an account dimension rule", response_model=None)
@with_route_context("dimension.rules.create", require_write=True)
async def create_rule(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, CreateAccountDimensionRuleSchema))
  except ValidationFailed as failed:
    return failed.response
  outcome = await rules.create_account_dimension_rule(_op_ctx(ctx), body)
  if not outcome.ok:
    return _failure(outcome, ctx.log, ctx)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": {"rule": outcome.data["rule"]}}, 201)


@router.patch("/dimensions/rules/{rule_id}", summary="Update an account dimension rule", response_model=None)
@with_route_context("dimension.rules.update", require_write=True)
async def update_rule(request: Request, ctx: RouteContext, rule_id: str) -> Response:
  """Value presence is re-validated against the EFFECTIVE rule_type (required carries no value)."""
  try:
    body = zod_output(await validate_body(request, UpdateAccountDimensionRuleSchema))
  except ValidationFailed as failed:
    return failed.response
  outcome = await rules.update_account_dimension_rule(_op_ctx(ctx), rule_id, body)
  if not outcome.ok:
    return _failure(outcome, ctx.log, ctx)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": {"rule": outcome.data["rule"]}})


@router.delete("/dimensions/rules/{rule_id}", summary="Delete an account dimension rule", response_model=None)
@with_route_context("dimension.rules.delete", require_write=True)
async def delete_rule(ctx: RouteContext, rule_id: str) -> Response:
  """Enforcement stops immediately; pausing without losing the configuration is is_active false."""
  outcome = await rules.delete_account_dimension_rule(_op_ctx(ctx), rule_id)
  if not outcome.ok:
    return _failure(outcome, ctx.log, ctx)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": outcome.data})


# ── the retro-tagging workbench ──────────────────────────────────────────────────────────────────────────────


@router.post("/dimensions/tagging/apply", summary="Bulk retag posted lines", response_model=None)
@with_route_context("dimensions.tagging.apply", require_write=True)
async def tagging_apply(request: Request, ctx: RouteContext) -> Response:
  """ONE dimensions object for ALL listed lines (the workbench groups lines by their resulting map and posts once
  per map), retagged as a replace, line by line through the audited retag. Failures are aggregated, not fatal: 200
  {data: {retagged, unchanged, failed: [{line_id, error}]}}; the retag's Swedish domain errors pass through as is."""
  try:
    body = await validate_body(request, DimensionTaggingApplySchema, log=ctx.log, operation="dimensions.tagging.apply")
  except ValidationFailed as failed:
    return failed.response
  outcome = await retag_lines(_op_ctx(ctx), [str(line_id) for line_id in body.line_ids], dict(body.dimensions), "replace", body.reason)
  if not outcome.ok:
    return _failure(outcome, ctx.log, ctx)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  data = outcome.data
  ctx.log.info("bulk retag applied", requested=len(body.line_ids), retagged=data["retagged"], unchanged=data["unchanged"], failedCount=len(data["failed"]))
  return _json({"data": {"retagged": data["retagged"], "unchanged": data["unchanged"], "failed": data["failed"]}})


_ENTRY_COLUMNS = "je.id, je.entry_date, je.voucher_number, je.voucher_series, je.description, je.reversed_by_id, je.reverses_id, je.fiscal_period_id"


@router.get("/dimensions/tagging/lines", summary="Posted vouchers for the retro-tagging workbench", response_model=None)
@with_route_context("dimensions.tagging.lines")
async def tagging_lines(request: Request, ctx: RouteContext) -> Response:
  """The verifikat is the unit of work: the filters select qualifying vouchers (period, entry-date range, free text,
  "has a line in the account range", "has an untagged line") and every line of each one comes back, so tagging a
  voucher always tags a complete verifikat. Reversal pairs are excluded unless include_annulled=1 (an annulled entry
  and its storno net to zero in every bucket while both carry the same tag). The cap counts vouchers (limit + 1
  fetched, `total_capped`)."""
  log = ctx.log
  try:
    q = validate_query(request.query_params, DimensionTaggingLinesQuerySchema, log=log, operation="dimensions.tagging.lines")
  except ValidationFailed as failed:
    return failed.response
  limit = int(q.limit)

  # Step 1: qualifying vouchers. The line-level filters (account range, only untagged) read "the voucher HAS such a
  # line": an EXISTS, so the voucher appears once however many lines match (PostgREST's !inner embed).
  where = ["je.company_id = :c", "je.status = 'posted'"]
  params: dict[str, Any] = {"c": ctx.company_id}
  if q.include_annulled != "1":
    where.append("je.reversed_by_id IS NULL AND je.reverses_id IS NULL")
  if q.period_id:
    where.append("je.fiscal_period_id = :period_id")
    params["period_id"] = q.period_id
  if q.date_from:
    where.append("je.entry_date >= :date_from")
    params["date_from"] = date.fromisoformat(q.date_from)
  if q.date_to:
    where.append("je.entry_date <= :date_to")
    params["date_to"] = date.fromisoformat(q.date_to)
  if q.text:
    # LIKE wildcards (\\ % _) escaped so they match literally, as the journal-entries list does.
    where.append("je.description ILIKE :text")
    params["text"] = f"%{invoices.escape_like_pattern(q.text)}%"
  line_filters = ["jel.journal_entry_id = je.id"]
  if q.account_from:
    line_filters.append("jel.account_number >= :account_from")
    params["account_from"] = q.account_from
  if q.account_to:
    line_filters.append("jel.account_number <= :account_to")
    params["account_to"] = q.account_to
  if q.only_untagged == "1":
    # dimensions is NOT NULL DEFAULT '{}', so the empty map is the complete "untagged" predicate.
    line_filters.append("jel.dimensions = '{}'::jsonb")
  where.append(f"EXISTS (SELECT 1 FROM journal_entry_lines jel WHERE {' AND '.join(line_filters)})")
  params["limit"] = limit + 1

  entries_read = await attempt(
    ctx.session,
    f"""
      SELECT {_ENTRY_COLUMNS} FROM journal_entries je
      WHERE {" AND ".join(where)}
      ORDER BY je.entry_date ASC, je.voucher_series ASC, je.voucher_number ASC, je.id ASC
      LIMIT :limit
    """,
    params,
  )
  if entries_read.error is not None:
    log.error("tagging voucher browse failed", error=str(entries_read.error))
    return error_response(entries_read.error, log, request_id=ctx.request_id)

  raw_entries = entries_read.rows
  total_capped = len(raw_entries) > limit
  entries = raw_entries[:limit] if total_capped else raw_entries
  if not entries:
    return _json({"data": {"vouchers": [], "total_capped": total_capped}})

  # Pair completion (annulled view only): a pair leg whose counter-entry fell outside the filters pulls the counter
  # in, so the workbench's motverifikat guard sees both legs (Srf U 14 gross reporting). Counters ride on top of the
  # cap: they are required for correctness, not part of the browsed page.
  if q.include_annulled == "1":
    present = {e["id"] for e in entries}
    counter_ids = list(dict.fromkeys(i for e in entries for i in (e["reversed_by_id"], e["reverses_id"]) if i is not None and i not in present))
    if counter_ids:
      counters = await attempt(
        ctx.session,
        text(f"SELECT {_ENTRY_COLUMNS} FROM journal_entries je WHERE je.company_id = :c AND je.status = 'posted' AND je.id = ANY(:ids)").bindparams(
          bindparam("ids", type_=ARRAY(Uuid()))
        ),
        {"c": ctx.company_id, "ids": counter_ids},
      )
      if counters.error is not None:
        log.error("tagging counter-voucher fetch failed", error=str(counters.error))
        return error_response(counters.error, log, request_id=ctx.request_id)
      entries = [*entries, *counters.rows]
      entries.sort(key=_voucher_order)

  # Step 2: the COMPLETE line set of each qualifying voucher, so voucher-level tagging covers the whole verifikat.
  try:
    async with ctx.session.begin_nested():
      line_rows = (
        (
          await ctx.session.execute(
            text("""
              SELECT id, account_number, debit_amount, credit_amount, dimensions, journal_entry_id, sort_order
              FROM journal_entry_lines WHERE journal_entry_id = ANY(:ids) ORDER BY id
            """).bindparams(bindparam("ids", type_=ARRAY(Uuid()))),
            {"ids": [e["id"] for e in entries]},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as err:
    log.error("tagging voucher line fetch failed", error=str(err))  # noqa: TRY400 (the TS's log.error)
    return error_response(err, log, request_id=ctx.request_id)

  lines_by_entry: dict[Any, list[Any]] = defaultdict(list)
  for line in line_rows:
    lines_by_entry[line["journal_entry_id"]].append(line)
  # The workbench shows lines in voucher order: (sort_order, id) inside each verifikat.
  for bucket in lines_by_entry.values():
    bucket.sort(key=lambda line: (line["sort_order"] or 0, str(line["id"])))

  vouchers = [
    {
      "journal_entry_id": e["id"],
      "entry_date": e["entry_date"],
      "voucher_number": e["voucher_number"],
      "voucher_series": e["voucher_series"],
      "description": e["description"],
      "annulled": bool(e["reversed_by_id"] or e["reverses_id"]),
      "reversed_by_id": e["reversed_by_id"],
      "reverses_id": e["reverses_id"],
      "fiscal_period_id": e["fiscal_period_id"],
      "lines": [
        {
          "id": line["id"],
          "account_number": line["account_number"],
          "debit_amount": line["debit_amount"],
          "credit_amount": line["credit_amount"],
          "dimensions": line["dimensions"] or {},
        }
        for line in lines_by_entry.get(e["id"], [])
      ],
    }
    for e in entries
  ]
  return _json({"data": {"vouchers": vouchers, "total_capped": total_capped}})


def _voucher_order(e: dict[str, Any]) -> tuple[Any, ...]:
  """entry_date, voucher_series ('' for none), voucher_number (0 for none), id: the TS's comparator."""
  return (e["entry_date"], e["voucher_series"] or "", e["voucher_number"] or 0, str(e["id"]))
