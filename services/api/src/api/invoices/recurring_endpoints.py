# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""Recurring invoice schedule routes (ports of src/app/api/invoices/recurring/**, invoicing.api.02), registered on
the invoices router and mounted minus /api:

  GET    /invoices/recurring              the company's schedules, newest first
  POST   /invoices/recurring              create a schedule with its lines
  GET    /invoices/recurring/{id}         one schedule with its customer and lines
  PATCH  /invoices/recurring/{id}         edit (header and/or a wholesale line replace), reactivate, re-phase
  DELETE /invoices/recurring/{id}         delete (lines cascade)
  POST   /invoices/recurring/{id}/run     generate (and with auto_send, send) an invoice now

The cron route is the invoices.recurring actor (api.invoices.jobs).
"""

from datetime import UTC, date, datetime, time
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.bookkeeping.rows import pg_row
from api.common.api_schemas.invoices import CreateRecurringScheduleSchema, UpdateRecurringScheduleSchema
from api.common.errors import error_response, error_response_from_code
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import ZodValidationError, parse, zod_output
from api.invoices.apply_recurring_schedule_update import apply_recurring_schedule_update, error_code
from api.invoices.endpoints import router
from api.invoices.insert_row import insert_returning, insert_rows
from api.invoices.recurring_placeholders import period_placeholder_problem
from api.invoices.recurring_run_date import run_date_matches_day_of_month
from api.invoices.recurring_schedule_items import RECURRING_ARTICLE_INVALID_MESSAGE, find_foreign_recurring_article_ids, to_recurring_schedule_item_row
from api.invoices.recurring_schedule_run import run_recurring_schedule, sessions_beside
from api.invoices.recurring_schedule_service import (
  RecurringInvoiceKeptError,
  RecurringRecordNotLandedError,
  compute_initial_run_date,
  compute_next_run_date,
  get_stockholm_date_hour,
  roll_next_run_date_forward,
)
from api.invoices.rows import select_one
from api.onboarding import service as onboarding_service

_ITEMS_JSON = (
  "COALESCE((SELECT json_agg(to_jsonb(it) ORDER BY it.sort_order, it.created_at, it.id) FROM recurring_invoice_schedule_items it"
  + " WHERE it.schedule_id = s.id), '[]'::json)"
)
# customer:customers(id,name,email) on the list and create; customer:customers(*) on the single read.
_CUSTOMER_BRIEF_JSON = "(SELECT json_build_object('id', c.id, 'name', c.name, 'email', c.email) FROM customers c WHERE c.id = s.customer_id)"
_CUSTOMER_FULL_JSON = "(SELECT to_jsonb(c) FROM customers c WHERE c.id = s.customer_id)"
_BY_ID = "s.id = CAST(CAST(:id AS text) AS uuid) AND s.company_id = CAST(:c AS uuid)"

_NOT_FOUND = {"error": "Schedule not found", "type": "not_found"}
_NO_EMAIL = {"error": "Customer has no email address: automatic sending requires one", "type": "validation_error"}


def now_utc() -> datetime:
  """`new Date()`; tests pin it."""
  return datetime.now(UTC)


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


def _validation_failed(e: ZodValidationError) -> JSONResponse:
  return JSONResponse(
    {
      "error": "Validation failed",
      "type": "validation_error",
      "errors": [{"field": ".".join(str(p) for p in i.path), "message": i.message, "code": i.code} for i in e.issues],
    },
    status_code=400,
  )


async def _maybe(session: AsyncSession, sql: str, values: dict[str, Any]) -> dict[str, Any] | None:
  """`const { data } = await ....single()` with the error ignored: the row, or None."""
  try:
    async with session.begin_nested():
      return await select_one(session, sql, values)
  except DBAPIError:
    return None


def _schedule_sql(customer_json: str, where: str) -> str:
  return f"SELECT s.*, {customer_json} AS customer, {_ITEMS_JSON} AS items FROM recurring_invoice_schedules s WHERE {where}"


async def _refuse_foreign_articles(ctx: RouteContext, items: list[dict[str, Any]]) -> Response | None:
  """Article links must be this company's articles (the FK alone does not prove that)."""
  try:
    invalid = await find_foreign_recurring_article_ids(ctx.session, ctx.company_id, items)
  except DBAPIError as e:
    ctx.log.error("failed to verify schedule articles", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"error": RECURRING_ARTICLE_INVALID_MESSAGE, "type": "validation_error"}, status_code=400) if invalid else None


@router.get("/invoices/recurring", summary="List recurring invoice schedules", response_model=None)
@with_route_context("recurring_invoice.list")
async def list_recurring_schedules(ctx: RouteContext) -> Response:
  try:
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text(_schedule_sql(_CUSTOMER_BRIEF_JSON, "s.company_id = CAST(:c AS uuid) ORDER BY s.created_at DESC")), {"c": str(ctx.company_id)}
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    ctx.log.error("failed to list recurring schedules", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)
  return _json({"data": [pg_row(r) for r in rows]})


@router.post("/invoices/recurring", summary="Create a recurring invoice schedule", response_model=None)
@with_route_context("recurring_invoice.create", require_write=True)
async def create_recurring_schedule(request: Request, ctx: RouteContext) -> Response:
  try:
    raw_body = json_parse(await request.body())
  except (ValueError, RecursionError):
    return JSONResponse({"error": "Invalid JSON in request body", "type": "validation_error"}, status_code=400)
  try:
    input_ = zod_output(parse(CreateRecurringScheduleSchema, raw_body))
  except ZodValidationError as e:
    ctx.log.warning("recurring schedule validation failed", issueCount=len(e.issues))
    return _validation_failed(e)

  # The customer belongs to this company (defense in depth + a clearer 404 than the FK violation).
  customer = await _maybe(
    ctx.session,
    "SELECT id, email FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": input_["customer_id"], "c": str(ctx.company_id)},
  )
  if customer is None:
    return JSONResponse({"error": "Customer not found", "type": "not_found"}, status_code=404)

  # auto_send without a customer email would silently degrade to a monthly draft + warning at cron time.
  if input_["auto_send"] and not customer.get("email"):
    return JSONResponse(_NO_EMAIL, status_code=400)

  if (refused := await _refuse_foreign_articles(ctx, input_["items"])) is not None:
    return refused

  # An explicit first run date fixes the month phase. It must sit on the schedule grid and cannot be in the past.
  if "start_date" in input_:
    if not run_date_matches_day_of_month(input_["start_date"], input_["day_of_month"]):
      return JSONResponse(
        {"error": "start_date must fall on day_of_month (clamped to the last day in shorter months)", "type": "validation_error"}, status_code=400
      )
    today_stockholm, _ = get_stockholm_date_hour(now_utc())
    if input_["start_date"] < today_stockholm:
      return JSONResponse({"error": "start_date cannot be in the past", "type": "validation_error"}, status_code=400)

  next_run_date = compute_initial_run_date(now_utc(), input_["day_of_month"], input_.get("start_date"))

  try:
    async with ctx.session.begin_nested():
      schedule = await insert_returning(
        ctx.session,
        "recurring_invoice_schedules",
        {
          "company_id": ctx.company_id,
          "user_id": ctx.user.id,
          "customer_id": input_["customer_id"],
          "name": input_["name"],
          "day_of_month": input_["day_of_month"],
          "interval_months": input_["interval_months"],
          "send_hour": input_["send_hour"],
          "payment_terms_days": input_["payment_terms_days"],
          "currency": input_["currency"],
          "your_reference": input_.get("your_reference"),
          "our_reference": input_.get("our_reference"),
          "notes": input_.get("notes"),
          "period_start": input_.get("period_start"),
          "auto_send": input_["auto_send"],
          "default_dimensions": input_.get("default_dimensions") or {},
          "next_run_date": next_run_date,
          "status": "active",
        },
      )
  except DBAPIError as e:
    ctx.log.error("failed to insert recurring schedule", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)

  item_rows = [to_recurring_schedule_item_row(schedule["id"], item, idx) for idx, item in enumerate(input_["items"])]
  try:
    async with ctx.session.begin_nested():
      await insert_rows(ctx.session, "recurring_invoice_schedule_items", item_rows)
  except DBAPIError as items_error:
    # Roll back the parent so a half-created schedule doesn't ship.
    try:
      async with ctx.session.begin_nested():
        await ctx.session.execute(
          text("DELETE FROM recurring_invoice_schedules WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"id": schedule["id"], "c": str(ctx.company_id)},
        )
    except DBAPIError:
      pass
    ctx.log.error("failed to insert schedule items; rolled back schedule", error=repr(items_error))
    return error_response(items_error, ctx.log, request_id=ctx.request_id)

  complete = await _maybe(ctx.session, _schedule_sql(_CUSTOMER_BRIEF_JSON, "s.id = CAST(:id AS uuid)"), {"id": schedule["id"]})
  return _json({"data": complete}, status_code=201)


@router.get("/invoices/recurring/{schedule_id}", summary="One recurring invoice schedule", response_model=None)
@with_route_context("recurring_invoice.get")
async def get_recurring_schedule(ctx: RouteContext, schedule_id: str) -> Response:
  data = await _maybe(ctx.session, _schedule_sql(_CUSTOMER_FULL_JSON, _BY_ID), {"id": schedule_id, "c": str(ctx.company_id)})
  if data is None:
    ctx.log.warning("recurring schedule not found", scheduleId=schedule_id)
    return JSONResponse(_NOT_FOUND, status_code=404)
  return _json({"data": data})


@router.patch("/invoices/recurring/{schedule_id}", summary="Edit a recurring invoice schedule", response_model=None)
@with_route_context("recurring_invoice.update", require_write=True)
async def update_recurring_schedule(request: Request, ctx: RouteContext, schedule_id: str) -> Response:
  try:
    raw_body = json_parse(await request.body())
  except (ValueError, RecursionError):
    return JSONResponse({"error": "Invalid JSON in request body", "type": "validation_error"}, status_code=400)
  try:
    input_ = zod_output(parse(UpdateRecurringScheduleSchema, raw_body))
  except ZodValidationError as e:
    return _validation_failed(e)

  items = input_.get("items")
  # Only forward fields the user actually supplied.
  update_row: dict[str, Any] = {k: v for k, v in input_.items() if k != "items"}
  by_id = {"id": schedule_id, "c": str(ctx.company_id)}

  # Turning auto_send on (or moving the schedule to another customer while it is on) requires a customer email.
  if input_.get("auto_send") is True or "customer_id" in input_:
    current = await _maybe(ctx.session, f"SELECT s.auto_send, s.customer_id FROM recurring_invoice_schedules s WHERE {_BY_ID}", by_id)
    if current is None:
      return JSONResponse(_NOT_FOUND, status_code=404)
    effective_auto_send = input_["auto_send"] if "auto_send" in input_ else current["auto_send"]
    if effective_auto_send:
      customer = await _maybe(
        ctx.session,
        "SELECT email FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": input_.get("customer_id") or current["customer_id"], "c": str(ctx.company_id)},
      )
      if not (customer or {}).get("email"):
        return JSONResponse(_NO_EMAIL, status_code=400)

  # Recompute next_run_date on reactivation or a changed day, unless the caller re-phases with an explicit date.
  if input_.get("status") == "active" or "day_of_month" in input_ or "next_run_date" in input_:
    existing = await _maybe(ctx.session, f"SELECT s.next_run_date, s.day_of_month, s.interval_months FROM recurring_invoice_schedules s WHERE {_BY_ID}", by_id)
    if existing is None:
      return JSONResponse(_NOT_FOUND, status_code=404)

    reactivating = input_.get("status") == "active"
    day_changed = "day_of_month" in input_ and input_["day_of_month"] != existing["day_of_month"]
    effective_day = input_["day_of_month"] if "day_of_month" in input_ else existing["day_of_month"]
    effective_interval = input_.get("interval_months") or existing.get("interval_months") or 1
    today_stockholm, _ = get_stockholm_date_hour(now_utc())
    stockholm_today = datetime.fromisoformat(today_stockholm).date()

    # An explicit next_run_date re-phases the schedule: on the grid for the effective day, strictly in the future.
    if "next_run_date" in input_:
      if not run_date_matches_day_of_month(input_["next_run_date"], effective_day):
        return JSONResponse(
          {"error": "next_run_date must fall on day_of_month (clamped to the last day in shorter months)", "type": "validation_error"}, status_code=400
        )
      if input_["next_run_date"] <= today_stockholm:
        return JSONResponse({"error": "next_run_date must be after today", "type": "validation_error"}, status_code=400)

    # Recompute to the next STRICTLY-future occurrence (never today: no same-hour surprise send) on a stale
    # reactivation or a changed day; other edits leave next_run_date alone.
    stale_on_reactivate = reactivating and existing["next_run_date"] <= today_stockholm
    if "next_run_date" not in input_ and (stale_on_reactivate or day_changed):
      if effective_interval == 1:
        rolled = compute_initial_run_date(datetime.combine(stockholm_today, time(), UTC), effective_day)
        update_row["next_run_date"] = compute_next_run_date(stockholm_today, effective_day) if rolled == today_stockholm else rolled
      else:
        # Interval schedules roll on their own month grid, keeping a quarterly schedule's phase.
        update_row["next_run_date"] = roll_next_run_date_forward(existing["next_run_date"], stockholm_today, effective_day, effective_interval)

    # A conscious reactivation invalidates any lingering warning.
    if reactivating:
      update_row["last_run_warning"] = None

  # Period placeholders need a period_start in effect after this update: merge with the stored row before deciding.
  if items is not None or "notes" in input_ or "period_start" in input_:
    stored = await _maybe(
      ctx.session,
      f"""
        SELECT s.notes, s.period_start,
               COALESCE((SELECT json_agg(json_build_object('description', it.description)) FROM recurring_invoice_schedule_items it
                          WHERE it.schedule_id = s.id), '[]'::json) AS items
          FROM recurring_invoice_schedules s WHERE {_BY_ID}
      """,
      by_id,
    )
    if stored is None:
      return JSONResponse(_NOT_FOUND, status_code=404)
    problem = period_placeholder_problem(
      notes=input_["notes"] if "notes" in input_ else stored["notes"],
      item_descriptions=[item.get("description") for item in (items if items is not None else stored["items"] or [])],
      period_start=input_["period_start"] if "period_start" in input_ else stored["period_start"],
    )
    if problem:
      return JSONResponse(
        {"error": "Validation failed", "type": "validation_error", "errors": [{"field": "period_start", "message": problem, "code": "custom"}]},
        status_code=400,
      )

  # Existence check BEFORE any write: with items the request writes two tables, so a 404 must not leave a header
  # update behind.
  if items:
    exists = await _maybe(ctx.session, f"SELECT s.id FROM recurring_invoice_schedules s WHERE {_BY_ID}", by_id)
    if exists is None:
      return JSONResponse(_NOT_FOUND, status_code=404)
    if (refused := await _refuse_foreign_articles(ctx, items)) is not None:
      return refused

  result = await apply_recurring_schedule_update(ctx.session, schedule_id=schedule_id, company_id=ctx.company_id, fields=update_row, items=items, log=ctx.log)
  if not result.ok:
    if result.stage == "header":
      ctx.log.error("failed to update recurring schedule", error=repr(result.error))
      return error_response(result.error, ctx.log, request_id=ctx.request_id)
    if not result.items_restored or not result.header_restored:
      # A compensation did not apply: the schedule may be half-saved, so say so instead of a clean failure.
      ctx.log.error(
        "recurring schedule update left a partial state",
        error=repr(result.error),
        scheduleId=schedule_id,
        stage=result.stage,
        itemsRestored=result.items_restored,
        headerRestored=result.header_restored,
      )
      return error_response_from_code(
        "INVOICE_RECURRING_UPDATE_PARTIAL",
        ctx.log,
        request_id=ctx.request_id,
        details={"pgCode": error_code(result.error), "stage": result.stage, "itemsRestored": result.items_restored, "headerRestored": result.header_restored},
      )
    # Clean rollback: keep the PG-mapped error so a CHECK violation surfaces its specific Swedish message.
    return error_response(result.error, ctx.log, request_id=ctx.request_id)

  complete = await _maybe(ctx.session, _schedule_sql(_CUSTOMER_FULL_JSON, _BY_ID), by_id)
  return _json({"data": complete})


@router.delete("/invoices/recurring/{schedule_id}", summary="Delete a recurring invoice schedule", response_model=None)
@with_route_context("recurring_invoice.delete", require_write=True)
async def delete_recurring_schedule(ctx: RouteContext, schedule_id: str) -> Response:
  # Items cascade-delete via FK ON DELETE CASCADE.
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("DELETE FROM recurring_invoice_schedules WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)"),
        {"id": schedule_id, "c": str(ctx.company_id)},
      )
  except DBAPIError as e:
    ctx.log.error("failed to delete recurring schedule", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"success": True})


@router.post("/invoices/recurring/{schedule_id}/run", summary="Generate an invoice from a recurring schedule now", response_model=None)
@with_route_context("recurring_invoice.run_now", require_write=True)
async def run_recurring_schedule_now(ctx: RouteContext, schedule_id: str) -> Response:
  """Generate (and with auto_send, email) an invoice from the schedule right now, active or paused: the user is clicking
  the button themselves. It makes the run the hourly job makes (run_recurring_schedule): the same claim, so a second click
  from another tab, or the job reaching the schedule meanwhile, gets 409 RECURRING_RUN_IN_PROGRESS instead of a second
  invoice (accounted#58); the same record on the schedule before the send, and the same hold for a run that did not finish
  (accounted#213).

  next_run_date moves only when this run is the one that was due: on or after the schedule's run date. It moves one
  interval past the date this run replaces, the job's own rule, and no further: a later date that has passed too is the
  stale roll's to report. A click ahead of the date is out of band and leaves the cadence alone."""
  schedule = await _maybe(
    ctx.session, f"SELECT s.*, {_ITEMS_JSON} AS items FROM recurring_invoice_schedules s WHERE {_BY_ID}", {"id": schedule_id, "c": str(ctx.company_id)}
  )
  if schedule is None:
    ctx.log.warning("recurring schedule not found for run-now", scheduleId=schedule_id)
    return JSONResponse(_NOT_FOUND, status_code=404)

  # Defence in depth (ASVS V2.3): mirror the cron. The service's email chokepoint enforces the sandbox rule too.
  suppress_auto_send = await onboarding_service.is_sandbox_company(ctx.session, ctx.company_id) if schedule["auto_send"] else False

  now = now_utc()
  today, _ = get_stockholm_date_hour(now)
  due = schedule["next_run_date"]
  try:
    outcome = await run_recurring_schedule(
      sessions_beside(ctx.session),
      schedule,
      now=now,
      suppress_auto_send=suppress_auto_send,
      # The run that was due is this one: the next is one interval past it, as the job's own record moves it.
      next_run_date=compute_next_run_date(date.fromisoformat(due), schedule["day_of_month"], schedule.get("interval_months") or 1) if due <= today else None,
      # Given back, the schedule says what it said before the click.
      given_back_warning=lambda _reason: schedule.get("last_run_warning"),
      log=ctx.log,
    )
  except RecurringInvoiceKeptError:
    # The invoice is in place, or may be: a second click could make another for the same period. The schedule says what to
    # check, and the run has logged the failure with the invoice id.
    return error_response_from_code("RECURRING_RUN_INVOICE_KEPT", ctx.log, request_id=ctx.request_id)
  except Exception as err:
    if isinstance(err, RecurringRecordNotLandedError) and err.held_at is None:
      # Another run claimed the schedule while this one created its invoice, and this run's draft is confirmed gone: the
      # other run bills the period. "Try again" would bill the next one early (accounted#213).
      ctx.log.info("run-now lost its claim to a concurrent run while creating its invoice", scheduleId=schedule_id)
      return error_response_from_code("RECURRING_RUN_IN_PROGRESS", ctx.log, request_id=ctx.request_id)
    ctx.log.error("run-now failed to generate invoice", error=repr(err), scheduleId=schedule_id)
    return error_response(err, ctx.log, request_id=ctx.request_id)
  result = outcome.result
  if not outcome.claimed or result is None:
    ctx.log.info("run-now lost the claim to a concurrent run", scheduleId=schedule_id)
    return error_response_from_code("RECURRING_RUN_IN_PROGRESS", ctx.log, request_id=ctx.request_id)

  return JSONResponse(
    {"data": {"invoiceId": result.invoice_id, "invoiceNumber": result.invoice_number, "autoSent": result.auto_sent, "warning": result.warning}}
  )
