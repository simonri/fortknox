"""Körjournal routes: ports of src/app/api/mileage/trips/route.ts, trips/[id]/route.ts, book/route.ts,
salary-push/route.ts, export/route.ts and distance/route.ts (purchasing.api.01).

  GET    /mileage/trips              the trip list (from, to, status, employee_id filters)
  POST   /mileage/trips              register a draft trip
  PATCH  /mileage/trips/{id}         edit a draft trip
  DELETE /mileage/trips/{id}         delete a draft trip
  POST   /mileage/book               book the period's draft trips as one milersättning verifikat
  POST   /mileage/salary-push        push the period's draft trips into a salary run as mileage_taxfree lines
  GET    /mileage/export             the körjournal as CSV (Skatteverket audit underlag)
  GET    /mileage/distance           a driving-distance suggestion (OSM, proxied server-side)

A booked trip is körjournal underlag for its verifikat: immutable and undeletable (a DB trigger backstops the delete).
"""

from typing import Any

from fastapi import Request
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from starlette.responses import JSONResponse, Response

from api.bookkeeping.rows import pg_row
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.api_schemas.tail import (
  BookMileagePeriodSchema,
  CreateMileageTripSchema,
  MileageDistanceQuerySchema,
  MileageSalaryPushSchema,
  UpdateMileageTripSchema,
)
from api.common.file_response import file_response
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.js_regex import js_re
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import zod_output
from api.expenses import mileage_distance, mileage_service
from api.expenses.mileage_csv import mileage_trips_to_csv
from api.expenses.router import router
from api.onboarding import service as onboarding_service

_ISO_DATE = js_re(ISO_DATE_RE)
_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))
_RELOAD = "Körjournalen ändrades samtidigt av en annan bokning. Ladda om och försök igen."
_NO_TRIPS = "Inga obokförda resor i den valda perioden"


def _error(message: str, status: int) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status)


@router.get("/mileage/trips", summary="List mileage trips", response_model=None)
@with_route_context("mileage.trips.list")
async def list_trips(request: Request, ctx: RouteContext) -> Response:
  q = request.query_params
  status = q.get("status")
  trips = await mileage_service.list_trips(
    ctx.session,
    ctx.company_id,
    from_=q.get("from") or None,
    to=q.get("to") or None,
    status=status if status in ("draft", "booked") else None,
    employee_id=q.get("employee_id") or None,
  )
  return JSONResponse({"data": trips})


@router.post("/mileage/trips", summary="Create a mileage trip", response_model=None)
@with_route_context("mileage.trips.create", require_write=True)
async def create_trip(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, CreateMileageTripSchema))
  except ValidationFailed as failed:
    return failed.response
  trip = await mileage_service.create_trip(ctx.session, ctx.company_id, ctx.user.id, body)
  return JSONResponse({"data": trip}, status_code=201)


async def _trip(ctx: RouteContext, trip_id: str, columns: str) -> dict[str, Any] | None:
  """`.maybeSingle()` with the error ignored: a malformed id reads as no row."""
  try:
    async with ctx.session.begin_nested():
      row = (
        (
          await ctx.session.execute(
            text(f"SELECT {columns} FROM mileage_trips WHERE company_id = :c AND id = CAST(:id AS uuid)"), {"c": ctx.company_id, "id": trip_id}
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError:
    return None
  return dict(row) if row is not None else None


@router.patch("/mileage/trips/{trip_id}", summary="Update a draft mileage trip", response_model=None)
@with_route_context("mileage.trips.update", require_write=True)
async def update_trip(request: Request, ctx: RouteContext, trip_id: str) -> Response:
  try:
    patch: dict[str, Any] = zod_output(await validate_body(request, UpdateMileageTripSchema))
  except ValidationFailed as failed:
    return failed.response

  existing = await _trip(ctx, trip_id, "id, status, vehicle_type, vehicle_registration")
  if existing is None:
    return _error("Resan hittades inte", 404)
  if existing["status"] != "draft":
    return _error("Resan är bokförd och kan inte ändras. Makulera verifikatet först.", 409)

  # The employees FK is not company-scoped: a newly assigned employee must belong to this company.
  if patch.get("employee_id"):
    employee = (
      await ctx.session.execute(
        text("SELECT id FROM employees WHERE company_id = :c AND id = CAST(:e AS uuid)"), {"c": ctx.company_id, "e": str(patch["employee_id"])}
      )
    ).first()
    if employee is None:
      return _error("Den anställda hittades inte i företaget", 400)

  # The förmånsbil regnr rule on the EFFECTIVE row (the partial update merged over the stored values).
  vehicle_type = patch.get("vehicle_type") or existing["vehicle_type"]
  registration = patch["vehicle_registration"] if "vehicle_registration" in patch else existing["vehicle_registration"]
  if vehicle_type != "own_car" and not (registration or "").strip():
    return _error("Ange registreringsnummer för förmånsbilen", 400)

  casts = {"trip_date": "date", "employee_id": "uuid"}
  sets = ", ".join(f"{k} = CAST(:{k} AS {casts[k]})" if k in casts else f"{k} = :{k}" for k in patch)
  values = {k: (str(v) if k in casts and v is not None else v) for k, v in patch.items()}
  try:
    async with ctx.session.begin_nested():
      updated = (
        (
          await ctx.session.execute(
            text(f"UPDATE mileage_trips SET {sets} WHERE company_id = :c__ AND id = CAST(:id__ AS uuid) AND status = 'draft' RETURNING *"),
            {**values, "c__": ctx.company_id, "id__": trip_id},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError:
    updated = None
  if updated is None:
    return _error("Resan kunde inte uppdateras", 500)
  return JSONResponse({"data": pg_row(updated)})


@router.delete("/mileage/trips/{trip_id}", summary="Delete a draft mileage trip", response_model=None)
@with_route_context("mileage.trips.delete", require_write=True)
async def delete_trip(request: Request, ctx: RouteContext, trip_id: str) -> Response:
  existing = await _trip(ctx, trip_id, "id, status")
  if existing is None:
    return _error("Resan hittades inte", 404)
  if existing["status"] != "draft":
    return _error("Resan är bokförd och kan inte tas bort (underlag bevaras enligt bokföringslagen).", 409)
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("DELETE FROM mileage_trips WHERE company_id = :c AND id = CAST(:id AS uuid) AND status = 'draft'"), {"c": ctx.company_id, "id": trip_id}
      )
  except DBAPIError:
    return _error("Resan kunde inte tas bort", 500)
  return JSONResponse({"data": {"deleted": True}})


@router.post("/mileage/book", summary="Book a mileage period", response_model=None)
@with_route_context("mileage.book", require_write=True)
async def book_mileage(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, BookMileagePeriodSchema))
  except ValidationFailed as failed:
    return failed.response

  result = await mileage_service.book_mileage_period(
    ctx.session,
    ctx.company_id,
    ctx.user.id,
    from_=str(body["from"]),
    to=str(body["to"]),
    entry_date=str(body["entry_date"]),
    counter_account=body.get("counter_account"),
    employee_id=str(body["employee_id"]) if body.get("employee_id") else None,
  )
  if not result.ok:
    if result.code == "NO_TRIPS":
      return _error(_NO_TRIPS, 400)
    if result.code == "MIXED_EMPLOYEES":
      return _error("Resorna i perioden gäller flera anställda. Bokför per anställd.", 400)
    if result.code == "COUNTER_ACCOUNT_NOT_ALLOWED":
      return JSONResponse(
        {"error": f"Motkontot passar inte resorna. Välj {' eller '.join(result.allowed)}.", "allowed": result.allowed},
        status_code=400,
      )
    if result.code == "PERIOD_NOT_OPEN":
      return _error("Bokföringsdatumet ligger i en stängd eller låst period", 400)
    if result.code in ("CLAIM_LOST", "TRIPS_CHANGED"):
      return _error(_RELOAD, 409)
    # STAMP_FAILED: the verifikat exists but some trips could not be marked booked. Loud, so the period is not booked
    # twice.
    ctx.log.error(
      "mileage stamp failed after verifikat creation",
      operation="mileage.book",
      companyId=str(ctx.company_id),
      entityType="journal_entry",
      entityId=result.journal_entry_id,
    )
    return _error(
      "Verifikatet skapades men alla resor kunde inte markeras som bokförda. Kontrollera körjournalen innan du bokför perioden igen.",
      500,
    )
  return JSONResponse(
    {
      "data": {
        "journal_entry_id": result.journal_entry_id,
        "voucher_series": result.voucher_series,
        "voucher_number": result.voucher_number,
        "trip_count": result.trip_count,
        "total_amount": result.total_amount,
        "summaries": result.summaries,
      }
    }
  )


@router.post("/mileage/salary-push", summary="Push mileage to a salary run", response_model=None)
@with_route_context("mileage.salary_push", require_write=True)
async def salary_push(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, MileageSalaryPushSchema))
  except ValidationFailed as failed:
    return failed.response
  result = await mileage_service.push_mileage_to_salary_run(
    ctx.session,
    ctx.company_id,
    run_id=str(body["run_id"]),
    employee_id=str(body["employee_id"]),
    from_=str(body["from"]),
    to=str(body["to"]),
    include_unassigned=body.get("include_unassigned"),
  )
  if not result.ok:
    match result.code:
      case "RUN_NOT_FOUND":
        return _error("Lönekörningen hittades inte", 404)
      case "EMPLOYEE_NOT_IN_RUN":
        return _error("Den anställda ingår inte i lönekörningen", 404)
      case "RUN_NOT_EDITABLE":
        return _error("Lönekörningen kan inte längre ändras", 409)
      case "NO_TRIPS":
        return _error(_NO_TRIPS, 400)
      case "CLAIM_LOST":
        return _error(_RELOAD, 409)
  return JSONResponse({"data": {"trip_count": result.trip_count, "total_amount": result.total_amount, "summaries": result.summaries}})


@router.get("/mileage/export", summary="Export the körjournal as CSV", response_model=None)
@with_route_context("mileage.export")
async def export_trips(request: Request, ctx: RouteContext) -> Response:
  """Körjournal CSV (Skatteverket audit underlag). The validated dates are also what the filename is built from, so
  nothing user-controlled reaches the header unchecked."""
  from_ = request.query_params.get("from") or None
  to = request.query_params.get("to") or None
  for value in (from_, to):
    if value is not None and _ISO_DATE.search(value) is None:
      return _error("Ogiltigt datum (ÅÅÅÅ-MM-DD)", 400)

  trips = await mileage_service.list_trips(ctx.session, ctx.company_id, from_=from_, to=to)
  # Oldest first in the export: a körjournal reads chronologically.
  trips.reverse()

  entry_ids = list(dict.fromkeys(t["journal_entry_id"] for t in trips if t.get("journal_entry_id")))
  voucher_labels: dict[str, str] = {}
  if entry_ids:
    rows = await ctx.session.execute(
      text("SELECT id::text AS id, voucher_series, voucher_number FROM journal_entries WHERE company_id = :c AND id = ANY(:ids)").bindparams(_IDS),
      {"c": ctx.company_id, "ids": entry_ids},
    )
    for entry in rows.mappings():
      voucher_labels[entry["id"]] = format_voucher(entry)

  # Driver attribution (BFL 5 kap 6-7 §): name the employee per trip.
  employee_ids = list(dict.fromkeys(t["employee_id"] for t in trips if t.get("employee_id")))
  driver_labels: dict[str, str] = {}
  if employee_ids:
    rows = await ctx.session.execute(
      text("SELECT id::text, first_name, last_name FROM employees WHERE company_id = :c AND id = ANY(:ids)").bindparams(_IDS),
      {"c": ctx.company_id, "ids": employee_ids},
    )
    for employee_id, first_name, last_name in rows:
      driver_labels[employee_id] = f"{first_name} {last_name}"

  csv = mileage_trips_to_csv(trips, voucher_labels, driver_labels)
  suffix = "_".join(v for v in (from_, to) if v)
  return file_response(csv, filename=f"korjournal{'_' + suffix if suffix else ''}.csv", content_type="text/csv; charset=utf-8")


@router.get("/mileage/distance", summary="Suggest a driving distance", response_model=None)
@with_route_context("mileage.distance")
async def mileage_distance_suggestion(request: Request, ctx: RouteContext) -> Response:
  """Proxies the OSM lookups server-side: the user's addresses never reach Nominatim/OSRM from their own browser. The
  sandbox guard keeps demo traffic off the public OSM budget."""
  try:
    query = zod_output(validate_query(request.query_params, MileageDistanceQuerySchema))
  except ValidationFailed as failed:
    return failed.response
  blocked = await onboarding_service.guard_sandbox(ctx.session, ctx.company_id)
  if blocked is not None:
    return blocked
  # None simply means "no suggestion": the form shows nothing.
  suggestion = await mileage_distance.fetch_distance_suggestion(query["from"], query["to"])
  return JSONResponse({"data": suggestion})
