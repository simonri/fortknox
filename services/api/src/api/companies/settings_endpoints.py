# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""Company settings routes (ports of src/app/api/settings/**/route.ts, tenancy.api.01):

  GET/POST/DELETE  /settings/booking-templates           list (system + company + team), create, soft delete
  PUT              /settings/booking-templates/{id}      update a company or team template
  POST/DELETE      /settings/booking-templates/{id}/hide hide/unhide a system template for the active company
  POST             /settings/booking-templates/{id}/touch record use (MRU ordering)
  GET              /settings/booking-templates/export    company templates as JSON
  POST             /settings/booking-templates/import    import exported templates
  GET/DELETE/PATCH /settings/counterparty-templates      learned templates: list / match, soft delete, rename
  GET              /settings/eu-trade-signal             EU trade in the ledger, read as the momsdeklaration reads it
  GET              /settings/ku-signal                   kontrolluppgift triggers (ägarlån interest, utdelning)
  POST/DELETE      /settings/invoice-font                custom invoice font
  POST/DELETE      /settings/logo                        company logo

Accounted scoped these reads and writes with RLS (btl_*, bth_*, btu_*, categorization_templates_*). The predicates
those policies held are explicit here: the caller's non-archived memberships and team memberships.
"""

import functools
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import UploadFile
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import rules_service
from api.bookkeeping import service as bookkeeping
from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.bookkeeping.service import BookingTemplateCategory, BookingTemplateEntityType, BookingTemplateLineSchema
from api.bookkeeping.template_library import library_lines_for_skattekonto, library_lines_touch_skattekonto, lines_without_dimensions
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.file_response import file_response
from api.common.invariants.uuid import is_uuid
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.sparse_patch import sparse_patch_body
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZodModel, ZodValidationError, ZString, max_len, min_len, parse, trim, uuid, zod_output
from api.companies import public_files
from api.companies.entity_type import is_entity_type, uses_ink2
from api.companies.router import router
from api.companies.settings_writer import write_company_settings
from api.invoices import service as invoices
from api.reports import service as reports
from api.skatteverket import service as skatteverket
from api.tax import service as tax


def _value(value: Any) -> Any:
  """A column value as PostgREST's JSON carried it: numeric as a JSON number, timestamps as ISO text."""
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, datetime):
    return value.isoformat()
  if isinstance(value, date):
    return value.isoformat()
  if hasattr(value, "hex") and type(value).__name__ == "UUID":
    return str(value)
  return value


def _row(mapping: Any) -> dict[str, Any]:
  return {key: _value(value) for key, value in dict(mapping).items()}


def _db_error(error: Any) -> JSONResponse:
  return JSONResponse({"error": get_error_message(error)}, status_code=500)


def _user_company_ids() -> str:
  """The caller's non-archived memberships (user_company_ids())."""
  return "(SELECT cm.company_id FROM company_members cm JOIN companies c ON c.id = cm.company_id WHERE cm.user_id = :user_id AND c.archived_at IS NULL)"


def _user_team_ids() -> str:
  """Accounted's user_team_ids(): teams the user created, UNION teams the user is a member of."""
  return "(SELECT t.id FROM teams t WHERE t.created_by = :user_id UNION SELECT tm.team_id FROM team_members tm WHERE tm.user_id = :user_id)"


async def _json_body(request: Request) -> Any:
  """request.json(): the parsed body, or ValueError."""
  return json_parse(await request.body())


# ── /settings/booking-templates ──────────────────────────────────────────────────────────────────────────────


class CreateBookingTemplateSchema(ZodModel):
  name: Annotated[ZString, min_len(1), max_len(200)]
  description: Annotated[ZString, max_len(2000)] = ""
  category: BookingTemplateCategory = "other"
  entity_type: BookingTemplateEntityType = "all"
  lines: Annotated[list[BookingTemplateLineSchema], min_len(2)]  # type: ignore[valid-type]
  team_id: Annotated[ZString, uuid()] = OMIT


class UpdateBookingTemplateSchema(ZodModel):
  name: Annotated[ZString, min_len(1), max_len(200)] = OMIT
  description: Annotated[ZString, max_len(2000)] = OMIT
  category: BookingTemplateCategory = OMIT
  entity_type: BookingTemplateEntityType = OMIT
  lines: Annotated[list[BookingTemplateLineSchema], min_len(2)] = OMIT  # type: ignore[valid-type]


class ImportTemplateSchema(ZodModel):
  name: Annotated[ZString, min_len(1), max_len(200)]
  description: Annotated[ZString, max_len(2000)] = ""
  category: BookingTemplateCategory = "other"
  entity_type: BookingTemplateEntityType = "all"
  # BookingTemplateLineSchema.omit({ dimensions: true }): the import drops the bag (lines_without_dimensions) instead
  # of judging it, as an omitted key is stripped.
  lines: Annotated[list[BookingTemplateLineSchema], min_len(2)]  # type: ignore[valid-type]


class ImportPayloadSchema(ZodModel):
  version: float
  templates: Annotated[list[ImportTemplateSchema], min_len(1), max_len(100)]


def _line_dicts(lines: list[Any]) -> list[dict[str, Any]]:
  return [zod_output(line) if isinstance(line, ZodModel) else line for line in lines]


def _lines_json(lines: Any) -> str:
  return json.dumps(zod_output(lines) if not isinstance(lines, list) else _line_dicts(lines))


def _malformed_id(ctx: RouteContext, id: str) -> JSONResponse | None:
  """withRouteContext's `uuidParams: { id: 'NOT_FOUND' }`: a path id that is not a uuid names no row, so the route
  answers its not-found before anything queries with it (after the auth, company and role gates)."""
  if is_uuid(id):
    return None
  return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, reason="path parameter id is not a uuid")


async def _insert_templates(ctx: RouteContext, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  inserted: list[dict[str, Any]] = []
  for row in rows:
    result = (
      (
        await ctx.session.execute(
          text("""
          INSERT INTO booking_template_library (company_id, team_id, created_by, name, description, category, entity_type, lines, is_system)
          VALUES (:company_id, :team_id, :created_by, :name, :description, :category, :entity_type, CAST(:lines AS jsonb), false)
          RETURNING *
        """),
          row,
        )
      )
      .mappings()
      .one()
    )
    inserted.append(_row(result))
  return inserted


@router.get("/settings/booking-templates", summary="Booking templates visible in the active company", response_model=None)
@with_route_context("booking_template.list")
async def list_booking_templates(ctx: RouteContext) -> Response:
  session = ctx.session
  # The team this company belongs to, so team-shared templates stay visible while the company is selected.
  team_id = (await session.execute(text("SELECT team_id FROM companies WHERE id = :c"), {"c": ctx.company_id})).scalar_one_or_none()

  # Scoped to the SELECTED company: system + this company + this company's team.
  scope = ["is_system = true", "company_id = :c"]
  if team_id is not None and is_uuid(str(team_id)):
    # btl_select: a team template is visible only to that team's members/creator (user_team_ids()).
    scope.append(f"(team_id = :t AND team_id IN {_user_team_ids()})")
  try:
    async with session.begin_nested():
      templates = (
        (
          await session.execute(
            text(f"SELECT * FROM booking_template_library WHERE is_active = true AND ({' OR '.join(scope)}) ORDER BY category, name"),
            {"c": ctx.company_id, "t": team_id, "user_id": ctx.user.id},
          )
        )
        .mappings()
        .all()
      )
  except SQLAlchemyError as e:
    return _db_error(e)

  # A failing usage or hidden lookup is non-fatal: default ordering, nothing hidden.
  usage: dict[str, datetime] = {}
  hidden: set[str] = set()
  try:
    async with session.begin_nested():
      for row in (
        await session.execute(text("SELECT template_id, last_used_at FROM booking_template_usage WHERE company_id = :c"), {"c": ctx.company_id})
      ).all():
        usage[str(row.template_id)] = row.last_used_at
  except SQLAlchemyError:
    usage = {}
  try:
    async with session.begin_nested():
      hidden = {
        str(r.template_id)
        for r in (await session.execute(text("SELECT template_id FROM booking_template_hidden WHERE company_id = :c"), {"c": ctx.company_id})).all()
      }
  except SQLAlchemyError:
    hidden = set()

  # Accounted's comparator, ported as written (its comment says most-recent first; its code orders used templates
  # oldest first, FOLLOWUPS): used before unused, used ones by ascending last_used_at, ties and the unused ones keep
  # their category/name order (stable sort). The datetimes are compared, not their text.
  def by_usage(a: Any, b: Any) -> int:
    a_used, b_used = usage.get(str(a["id"])), usage.get(str(b["id"]))
    if a_used and b_used:
      if b_used > a_used:
        return -1
      if b_used < a_used:
        return 1
      return 0
    if a_used:
      return -1
    if b_used:
      return 1
    return 0

  # System templates name the skattekonto as 1630; a company that runs it on 2012 (an enskild firma, PH 175) gets them
  # on 2012, so every client that applies one books where the skattekonto guards look.
  skattekonto_account = (
    await skatteverket.resolve_skattekonto_account(session, ctx.company_id)
    if any(t["is_system"] and library_lines_touch_skattekonto(t["lines"] if isinstance(t["lines"], list) else None) for t in templates)
    else None
  )

  def decorate(t: Any) -> dict[str, Any]:
    row = _row(t)
    if t["is_system"] and isinstance(t["lines"], list):
      row["lines"] = library_lines_for_skattekonto(t["lines"], skattekonto_account)
    return {**row, "last_used_at": _value(usage.get(str(t["id"]))), "is_hidden": str(t["id"]) in hidden}

  ordered = sorted(templates, key=functools.cmp_to_key(by_usage))
  return JSONResponse({"data": [decorate(t) for t in ordered]})


@router.post("/settings/booking-templates", summary="Create a booking template", response_model=None)
@with_route_context("booking_template.create", require_write=True)
async def create_booking_template(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, CreateBookingTemplateSchema)
  except ValidationFailed as failed:
    return failed.response
  team_id = body.team_id if "team_id" in body.model_fields_set else None
  # Insertable as btl_insert allowed: the active company, or a team of the caller's.
  if team_id is not None:
    member = (await ctx.session.execute(text(f"SELECT CAST(:t AS uuid) IN {_user_team_ids()}"), {"t": team_id, "user_id": ctx.user.id})).scalar_one()
    if not member:
      return _db_error({"code": "42501", "message": 'new row violates row-level security policy for table "booking_template_library"'})
  try:
    async with ctx.session.begin_nested():
      [row] = await _insert_templates(
        ctx,
        [
          {
            "company_id": None if team_id else ctx.company_id,
            "team_id": team_id,
            "created_by": ctx.user.id,
            "name": body.name,
            "description": body.description,
            "category": body.category,
            "entity_type": body.entity_type,
            # A team template is stored without the dimensions on its lines: the codes are one company's own, and
            # every company of the team books the template.
            "lines": _lines_json(lines_without_dimensions(_line_dicts(body.lines)) if team_id else body.lines),
          }
        ],
      )
  except SQLAlchemyError as e:
    return _db_error(e)
  return JSONResponse({"data": row}, status_code=201)


@router.delete("/settings/booking-templates", summary="Soft-delete a booking template", response_model=None)
@with_route_context("booking_template.delete", require_write=True)
async def delete_booking_template(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await _json_body(request)
  except (ValueError, RecursionError):
    return JSONResponse({"error": "Invalid request body"}, status_code=400)
  template_id = body.get("id") if isinstance(body, dict) else None
  if not template_id:
    return JSONResponse({"error": "Missing id"}, status_code=400)
  # btl_update: never a system template; only the caller's companies' or teams' templates.
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text(f"""
          UPDATE booking_template_library SET is_active = false
          WHERE id = CAST(:id AS uuid) AND NOT is_system
            AND (company_id IN {_user_company_ids()} OR (company_id IS NULL AND team_id IN {_user_team_ids()}))
        """),
        {"id": str(template_id), "user_id": ctx.user.id},
      )
  except SQLAlchemyError as e:
    return _db_error(e)
  return JSONResponse({"data": {"success": True}})


@router.put("/settings/booking-templates/{id}", summary="Update a booking template", response_model=None)
@with_route_context("booking_template.update", require_write=True)
async def update_booking_template(request: Request, ctx: RouteContext, id: str) -> Response:
  """A team template's lines are stored without dimensions: the codes are one company's own, and every company of
  the team books the template."""
  if (malformed := _malformed_id(ctx, id)) is not None:
    return malformed
  session = ctx.session
  try:
    patch = await validate_body(request, sparse_patch_body(UpdateBookingTemplateSchema))
  except ValidationFailed as failed:
    return failed.response

  try:
    async with session.begin_nested():
      existing = (
        await session.execute(
          text(f"""
            SELECT id, company_id, team_id, is_system FROM booking_template_library
            WHERE id = CAST(:id AS uuid)
              AND (is_system OR company_id IN {_user_company_ids()} OR team_id IN {_user_team_ids()})
          """),
          {"id": id, "user_id": ctx.user.id},
        )
      ).one_or_none()
  except SQLAlchemyError as e:
    return _db_error(e)
  # System templates are never editable; reported as not-found, matching the RLS view.
  if existing is None or existing.is_system:
    return JSONResponse({"error": "Mallen hittades inte"}, status_code=404)

  # Only templates of the ACTIVE company, or shared with its team, are editable in this context.
  if existing.company_id is not None:
    if existing.company_id != ctx.company_id:
      return JSONResponse({"error": "Mallen hittades inte"}, status_code=404)
  elif existing.team_id is not None:
    company_team = (await session.execute(text("SELECT team_id FROM companies WHERE id = :c"), {"c": ctx.company_id})).scalar_one_or_none()
    if company_team is None or company_team != existing.team_id:
      return JSONResponse({"error": "Mallen hittades inte"}, status_code=404)
  else:
    # A non-system template with neither scope should not exist; refuse rather than let anyone edit an orphan.
    return JSONResponse({"error": "Mallen hittades inte"}, status_code=404)

  # A team template (a team and no company: the table allows no other mix) never stores dimensions on its lines,
  # whoever sends them.
  if existing.company_id is None and existing.team_id is not None and patch.get("lines"):
    patch = {**patch, "lines": lines_without_dimensions(_line_dicts(patch["lines"]))}
  values = {key: (_lines_json(value) if key == "lines" else value) for key, value in patch.items()}
  sets = ", ".join(f"{key} = CAST(:{key} AS jsonb)" if key == "lines" else f"{key} = :{key}" for key in values)
  try:
    async with session.begin_nested():
      if sets:
        row = (
          (
            await session.execute(
              text(f"UPDATE booking_template_library SET {sets} WHERE id = :id AND is_system = false RETURNING *"), {**values, "id": existing.id}
            )
          )
          .mappings()
          .one_or_none()
        )
      else:
        # An empty patch: PostgREST's .update({}) wrote nothing and returned the row.
        row = (
          (await session.execute(text("SELECT * FROM booking_template_library WHERE id = :id AND is_system = false"), {"id": existing.id}))
          .mappings()
          .one_or_none()
        )
  except SQLAlchemyError as e:
    return _db_error(e)
  # The row can vanish between the scope check and the update.
  if row is None:
    return JSONResponse({"error": "Mallen hittades inte"}, status_code=404)
  return JSONResponse({"data": _row(row)})


@router.post("/settings/booking-templates/{id}/hide", summary="Hide a system template for the active company", response_model=None)
@with_route_context("booking_template.hide", require_write=True)
async def hide_booking_template(ctx: RouteContext, id: str) -> Response:
  if (malformed := _malformed_id(ctx, id)) is not None:
    return malformed
  session = ctx.session
  try:
    async with session.begin_nested():
      template = (
        await session.execute(
          # btl_select: a template of a company or team the caller does not belong to is not found.
          text(f"""
            SELECT id, is_system, is_active FROM booking_template_library
            WHERE id = CAST(:id AS uuid)
              AND (is_system OR company_id IN {_user_company_ids()} OR team_id IN {_user_team_ids()})
          """),
          {"id": id, "user_id": ctx.user.id},
        )
      ).one_or_none()
  except SQLAlchemyError as e:
    return _db_error(e)
  if template is None or not template.is_active:
    return JSONResponse({"error": "Template not found"}, status_code=404)
  if not template.is_system:
    return JSONResponse({"error": "Only system templates can be hidden"}, status_code=400)
  # The conflict arm does nothing: a concurrent re-hide is a no-op success.
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO booking_template_hidden (template_id, company_id, hidden_by) VALUES (:t, :c, :u)
          ON CONFLICT (template_id, company_id) DO NOTHING
        """),
        {"t": template.id, "c": ctx.company_id, "u": ctx.user.id},
      )
  except SQLAlchemyError as e:
    return _db_error(e)
  return JSONResponse({"data": {"success": True}})


@router.delete("/settings/booking-templates/{id}/hide", summary="Unhide a system template for the active company", response_model=None)
@with_route_context("booking_template.unhide", require_write=True)
async def unhide_booking_template(ctx: RouteContext, id: str) -> Response:
  if (malformed := _malformed_id(ctx, id)) is not None:
    return malformed
  # Unhide is idempotent: deleting a row that does not exist is a success.
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("DELETE FROM booking_template_hidden WHERE template_id = CAST(:t AS uuid) AND company_id = :c"), {"t": id, "c": ctx.company_id}
      )
  except SQLAlchemyError as e:
    return _db_error(e)
  return JSONResponse({"data": {"success": True}})


@router.post("/settings/booking-templates/{id}/touch", summary="Record that a template was applied", response_model=None)
@with_route_context("booking_template.touch", require_write=True)
async def touch_booking_template(ctx: RouteContext, id: str) -> Response:
  if (malformed := _malformed_id(ctx, id)) is not None:
    return malformed
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("""
          INSERT INTO booking_template_usage (template_id, company_id, last_used_at) VALUES (CAST(:t AS uuid), :c, :at)
          ON CONFLICT (template_id, company_id) DO UPDATE SET last_used_at = EXCLUDED.last_used_at
        """),
        {"t": id, "c": ctx.company_id, "at": datetime.now(UTC)},
      )
  except SQLAlchemyError as e:
    return _db_error(e)
  return JSONResponse({"data": {"success": True}})


@router.get("/settings/booking-templates/export", summary="Export company templates as JSON", response_model=None)
@with_route_context("booking_template.export")
async def export_booking_templates(ctx: RouteContext) -> Response:
  try:
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text("""
            SELECT name, description, category, entity_type, lines FROM booking_template_library
            WHERE company_id = :c AND is_active = true AND is_system = false ORDER BY category, name
          """),
            {"c": ctx.company_id},
          )
        )
        .mappings()
        .all()
      )
  except SQLAlchemyError as e:
    return _db_error(e)
  return file_response(
    json.dumps({"version": 1, "templates": [dict(r) for r in rows]}, indent=2, ensure_ascii=False).encode(),
    filename="bokforingsmallar.json",
    content_type="application/json",
  )


@router.post("/settings/booking-templates/import", summary="Import templates exported from another company", response_model=None)
@with_route_context("booking_template.import", require_write=True)
async def import_booking_templates(request: Request, ctx: RouteContext) -> Response:
  try:
    raw = await _json_body(request)
  except (ValueError, RecursionError):
    return JSONResponse({"error": "Invalid JSON"}, status_code=400)
  try:
    payload = parse(ImportPayloadSchema, raw)
  except ZodValidationError as e:
    issues = [{"code": i.code, "path": i.path, "message": i.message, **i.params} for i in e.issues]
    return JSONResponse({"error": "Invalid import format", "details": issues}, status_code=400)
  rows = [
    {
      "company_id": ctx.company_id,
      "team_id": None,
      "created_by": ctx.user.id,
      "name": t.name,
      "description": t.description,
      "category": t.category,
      "entity_type": t.entity_type,
      # A line's dimensions are not imported: the codes are the exporting company's own, not this company's.
      "lines": _lines_json(lines_without_dimensions(_line_dicts(t.lines))),
    }
    for t in payload.templates
  ]
  try:
    async with ctx.session.begin_nested():
      inserted = await _insert_templates(ctx, rows)
  except SQLAlchemyError as e:
    return _db_error(e)
  return JSONResponse({"data": inserted, "imported": len(inserted)}, status_code=201)


# ── /settings/counterparty-templates ─────────────────────────────────────────────────────────────────────────


class RenameCounterpartyTemplateSchema(ZodModel):
  id: Annotated[ZString, uuid()]
  counterparty_name: Annotated[ZString, trim(), min_len(1), max_len(100)]


@router.get("/settings/counterparty-templates", summary="Learned counterparty templates, or the match for a name", response_model=None)
@with_route_context("counterparty_template.list")
async def list_counterparty_templates(request: Request, ctx: RouteContext) -> Response:
  # ?counterparty=<raw name>: the tiered matcher the booking flows use, against a name probe.
  counterparty = (request.query_params.get("counterparty") or "").strip()
  if counterparty:
    if len(counterparty) > 200:
      return JSONResponse({"error": "counterparty too long"}, status_code=400)
    probe = {"id": "probe", "merchant_name": None, "description": counterparty}
    match = await bookkeeping.find_counterparty_template(ctx.session, ctx.company_id, probe)
    return JSONResponse({"data": {"template": match.template, "match_method": match.match_method, "confidence": match.confidence} if match else None})
  # Every active template (Accounted paged past PostgREST's 1,000-row page); id breaks occurrence_count ties.
  try:
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text("SELECT * FROM categorization_templates WHERE company_id = :c AND is_active = true ORDER BY occurrence_count DESC, id"), {"c": ctx.company_id}
          )
        )
        .mappings()
        .all()
      )
  except SQLAlchemyError as e:
    return _db_error(e)
  return JSONResponse({"data": [_row(r) for r in rows]})


@router.delete("/settings/counterparty-templates", summary="Soft-delete a learned counterparty template", response_model=None)
@with_route_context("counterparty_template.delete", require_write=True)
async def delete_counterparty_template(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await _json_body(request)
  except (ValueError, RecursionError):
    return JSONResponse({"error": "Invalid request body"}, status_code=400)
  template_id = body.get("id") if isinstance(body, dict) else None
  if not template_id:
    return JSONResponse({"error": "Missing id"}, status_code=400)
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("UPDATE categorization_templates SET is_active = false WHERE id = CAST(:id AS uuid) AND company_id = :c"),
        {"id": str(template_id), "c": ctx.company_id},
      )
  except SQLAlchemyError as e:
    return _db_error(e)
  return JSONResponse({"data": {"success": True}})


@router.patch("/settings/counterparty-templates", summary="Rename a learned counterparty template", response_model=None)
@with_route_context("counterparty_template.rename", require_write=True)
async def rename_counterparty_template(request: Request, ctx: RouteContext) -> Response:
  """Rename a learned template (rules_service.rename_counterparty_template, the same rename
  gnubok_rename_counterparty_template stages). The old name is kept as an alias so the matcher and the learn path
  keep landing on this row for the merchant it was learned from."""
  try:
    body = await validate_body(request, RenameCounterpartyTemplateSchema)
  except ValidationFailed as failed:
    return failed.response
  try:
    outcome = await rules_service.rename_counterparty_template(ctx.session, ctx.company_id, body.id, body.counterparty_name)
  except SQLAlchemyError as e:
    return _db_error(e)
  if outcome.ok:
    return JSONResponse({"data": outcome.template})
  if outcome.reason == "NAME_TOO_SHORT":
    return error_response_from_code(
      "VALIDATION_ERROR",
      ctx.log,
      request_id=ctx.request_id,
      message_sv="Namnet måste vara minst två tecken",
      message_en="The name must be at least two characters",
    )
  if outcome.reason == "NOT_FOUND":
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, message_sv="Mallen hittades inte", message_en="Template not found")
  return error_response_from_code(
    "CONFLICT",
    ctx.log,
    request_id=ctx.request_id,
    message_sv="Det finns redan en mall med det här namnet",
    message_en="A template with this name already exists",
  )


# ── Ledger signals ───────────────────────────────────────────────────────────────────────────────────────────

# How far back to look for EU trade.
LOOKBACK_MONTHS = 15


def lookback_since(today: str) -> str:
  """`since = new Date(`${today}T00:00:00Z`); since.setUTCMonth(since.getUTCMonth() - 15)` as its date. setUTCMonth
  keeps the day and rolls an overflow forward (31 May - 15 months = 3 March), unlike a clamping month delta."""
  day = date.fromisoformat(today)
  year, month0 = divmod(day.year * 12 + day.month - 1 - LOOKBACK_MONTHS, 12)
  return (date(year, month0 + 1, 1) + timedelta(days=day.day - 1)).isoformat()


@router.get("/settings/eu-trade-signal", summary="Whether the ledger shows EU trade", response_model=None)
@with_route_context("settings.eu_trade_signal")
async def eu_trade_signal(ctx: RouteContext) -> Response:
  """EU trade in the ledger over the last 15 months, read as the momsdeklaration reads it (the same rutor, the
  company's own momskoder included): has_eu_sales (rutor 35, 38, 39) is a periodisk sammanställning obligation (SFL 35
  kap.); has_eu_purchases (rutor 20, 21, 37), with EU sales, makes helårsmoms due earlier. The settings page prompts
  with it; it never flips the flags itself."""
  today = today_iso_stockholm()
  ledger = await reports.load_vat_declaration_ledger(ctx.session, ctx.company_id, lookback_since(today), today)
  trade = reports.eu_trade_in_rutor(ledger["rutor"])
  purchases, sales = trade["purchases"], trade["sales"]
  return JSONResponse({"data": {"has_eu_sales": len(sales) > 0, "has_eu_purchases": len(purchases) > 0, "eu_trade_rutor": [*purchases, *sales]}})


@router.get("/settings/ku-signal", summary="Whether the ledger shows kontrolluppgift-relevant postings", response_model=None)
@with_route_context("settings.ku_signal")
async def ku_signal(ctx: RouteContext) -> Response:
  """An aktiebolag (or ekonomisk förening) whose ledger shows interest paid on a loan from the owner, or utdelning,
  owes kontrolluppgifter on 31 January (SFL 17 kap., 24 kap. 1 §), and AGI covers neither. The rule is the tax
  module's (lib/tax/ku-signal.ts); the answer names what triggered it. The window is the previous and the current
  calendar year. The settings page prompts with it; it never flips the flag itself."""
  entity_type = None
  try:
    async with ctx.session.begin_nested():
      entity_type = (
        await ctx.session.execute(text("SELECT entity_type FROM company_settings WHERE company_id = :c"), {"c": ctx.company_id})
      ).scalar_one_or_none()
  except SQLAlchemyError as e:
    # Best-effort signal: no signal, but the failure stays observable.
    ctx.log.warning("ku-signal: company_settings lookup failed", code=getattr(getattr(e, "orig", None), "sqlstate", None))
  # KU31 on utdelning and the kontrolluppgift on interest to members apply to every form that files INK2.
  if not is_entity_type(entity_type) or not uses_ink2(entity_type):
    return JSONResponse({"data": {"has_ku_signal": False, "triggers": []}})

  since = f"{int(today_iso_stockholm()[:4]) - 1}-01-01"
  company_id = ctx.company_id

  def entries(q: EntryLinesQuery) -> EntryLinesQuery:
    return q.eq("company_id", company_id).eq("status", "posted").neq("source_type", "storno").gte("entry_date", since)

  def lines_filter(q: EntryLinesQuery) -> EntryLinesQuery:
    # The loan, dividend and räntekostnad accounts; the rule pairs them per verifikat.
    accounts = [*tax.OWNER_LOAN_ACCOUNTS, tax.DIVIDEND_ACCOUNT]
    return q.where("account_number = ANY(:ku_accounts) OR (account_number >= '8400' AND account_number <= '8429')", ku_accounts=accounts)

  rows = await fetch_entry_lines(
    ctx.session,
    entry_columns="id, entry_date",
    line_columns="journal_entry_id, account_number, debit_amount, credit_amount",
    filter_entries=entries,
    filter_lines=lines_filter,
  )
  closing_ids: set[str] = set()
  try:
    async with ctx.session.begin_nested():
      closing_ids = {
        str(r.closing_entry_id)
        for r in (
          await ctx.session.execute(
            text("SELECT closing_entry_id FROM fiscal_periods WHERE company_id = :c AND closing_entry_id IS NOT NULL"), {"c": company_id}
          )
        ).all()
      }
  except SQLAlchemyError as e:
    ctx.log.warning("ku-signal: fiscal_periods lookup failed", code=getattr(getattr(e, "orig", None), "sqlstate", None))

  lines = [
    {
      "journal_entry_id": str(r["journal_entry_id"]),
      "account_number": r["account_number"],
      "debit_amount": _signal_amount(r["debit_amount"]),
      "credit_amount": _signal_amount(r["credit_amount"]),
      "entry_date": _value(r["journal_entries"]["entry_date"]),
    }
    for r in rows
    if r["account_number"] == tax.DIVIDEND_ACCOUNT or r["account_number"] in tax.OWNER_LOAN_ACCOUNTS or tax.is_owner_loan_interest_account(r["account_number"])
  ]
  triggers = [{key: _value(v) for key, v in trigger.items()} for trigger in tax.ku_signal_triggers(lines, closing_ids)]
  return JSONResponse({"data": {"has_ku_signal": len(triggers) > 0, "triggers": triggers}})


def _signal_amount(value: Any) -> Decimal:
  """`Number(x) || 0` on a numeric money column: null, NaN and anything unparseable are 0."""
  if value is None:
    return Decimal(0)
  try:
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
  except (InvalidOperation, ValueError):
    return Decimal(0)
  return Decimal(0) if amount.is_nan() else amount


# ── /settings/invoice-font ───────────────────────────────────────────────────────────────────────────────────

INVOICE_FONTS_BUCKET = "invoice-fonts"
ALLOWED_FONT_EXTENSIONS = frozenset({"ttf", "woff"})


def safe_display_name(file_name: str, extension: str) -> str:
  import re

  base_name = re.split(r"[\\/]", file_name)[-1] if file_name else f"invoice-font.{extension}"
  cleaned = re.sub(r"[\x00-\x1f\x7f]", "", base_name).strip()
  return (cleaned or f"invoice-font.{extension}")[:200]


def _now_ms() -> int:
  return int(datetime.now(UTC).timestamp() * 1000)


async def _form_file(request: Request) -> UploadFile | None:
  form = await request.form()
  file = form.get("file")
  return file if isinstance(file, UploadFile) else None


async def _write_settings(ctx: RouteContext, columns: dict[str, Any]) -> Response | None:
  """writeCompanySettings for the active company; None once written, else the operation failure's envelope."""
  saved = await write_company_settings(ctx.session, ctx.user.id, ctx.company_id, columns)
  return None if saved.ok else operations.session_failure_response(saved, ctx.log, ctx.request_id)


@router.post("/settings/invoice-font", summary="Upload a custom invoice font", response_model=None)
@with_route_context("settings.invoice-font.upload", require_admin=True)
async def upload_invoice_font(request: Request, ctx: RouteContext) -> Response:
  file = await _form_file(request)
  if file is None:
    return JSONResponse({"error": "Ingen typsnittsfil angiven."}, status_code=400)

  name = file.filename or ""
  extension = name.split(".")[-1].lower() if name else ""
  if extension not in ALLOWED_FONT_EXTENSIONS:
    return JSONResponse({"error": "Otillåten filtyp. Tillåtna format är TTF och WOFF."}, status_code=400)
  if (file.size or 0) > invoices.INVOICE_FONT_UPLOAD_MAX_BYTES:
    return JSONResponse({"error": f"Filen är för stor (max {invoices.INVOICE_FONT_UPLOAD_MAX_MB} MB)."}, status_code=400)

  content = await file.read()
  file_format = invoices.detect_invoice_font_file_format(content)
  if not file_format or file_format != extension:
    return JSONResponse({"error": "Filen är inte ett giltigt TTF- eller WOFF-typsnitt."}, status_code=400)

  file_name = f"invoice-font-{_now_ms()}.{file_format}"
  storage_path = f"{ctx.company_id}/{file_name}"
  try:
    await public_files.upload(INVOICE_FONTS_BUCKET, storage_path, content, invoices.get_invoice_font_content_type(file_format))
  except Exception as e:
    return JSONResponse({"error": f"Uppladdning misslyckades: {get_error_message(e)}"}, status_code=500)

  display_name = safe_display_name(name, file_format)
  failed = await _write_settings(ctx, {"invoice_font_family": "Custom", "invoice_custom_font_path": storage_path, "invoice_custom_font_name": display_name})
  if failed is not None:
    await public_files.remove(INVOICE_FONTS_BUCKET, [storage_path])
    return failed

  obsolete = [f"{ctx.company_id}/{stored}" for stored in await public_files.list_names(INVOICE_FONTS_BUCKET, str(ctx.company_id)) if stored != file_name]
  if obsolete:
    await public_files.remove(INVOICE_FONTS_BUCKET, obsolete)

  return JSONResponse({"data": {"invoice_font_family": "Custom", "invoice_custom_font_path": storage_path, "invoice_custom_font_name": display_name}})


@router.delete("/settings/invoice-font", summary="Remove the custom invoice font", response_model=None)
@with_route_context("settings.invoice-font.delete", require_admin=True)
async def delete_invoice_font(ctx: RouteContext) -> Response:
  failed = await _write_settings(ctx, {"invoice_font_family": "Helvetica", "invoice_custom_font_path": None, "invoice_custom_font_name": None})
  if failed is not None:
    return failed
  existing = await public_files.list_names(INVOICE_FONTS_BUCKET, str(ctx.company_id))
  if existing:
    await public_files.remove(INVOICE_FONTS_BUCKET, [f"{ctx.company_id}/{name}" for name in existing])
  return JSONResponse({"data": {"invoice_font_family": "Helvetica", "invoice_custom_font_path": None, "invoice_custom_font_name": None}})


# ── /settings/logo ───────────────────────────────────────────────────────────────────────────────────────────

LOGOS_BUCKET = "logos"
# Raster formats only, decided by the file's magic bytes, never by the declared Content-Type: the logos bucket is
# public, and an SVG (or HTML declared as an image) would be a script-capable document on a public URL.
LOGO_TYPE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
LOGO_TYPE_ERROR = "Otillåten filtyp. Tillåtna: PNG, JPG, WebP."


@router.post("/settings/logo", summary="Upload the company logo", response_model=None)
@with_route_context("settings.logo.upload", require_admin=True)
async def upload_logo(request: Request, ctx: RouteContext) -> Response:
  file = await _form_file(request)
  if file is None:
    return JSONResponse({"error": "Ingen fil angiven"}, status_code=400)
  if (file.size or 0) > invoices.LOGO_UPLOAD_MAX_BYTES:
    return JSONResponse({"error": f"Filen är för stor (max {invoices.LOGO_UPLOAD_MAX_MB} MB)."}, status_code=400)

  content = await file.read()
  detected = bookkeeping.detect_file_magic(content)
  extension = LOGO_TYPE_EXTENSIONS.get(detected) if detected else None
  if not detected or not extension:
    return JSONResponse({"error": LOGO_TYPE_ERROR}, status_code=400)
  storage_path = f"{ctx.company_id}/logo-{_now_ms()}.{extension}"

  # The files the company has now, removed only once the row points at the new one: a write that did not land keeps
  # the logo it had.
  existing = await public_files.list_names(LOGOS_BUCKET, str(ctx.company_id))

  try:
    await public_files.upload(LOGOS_BUCKET, storage_path, content, detected)
  except Exception as e:
    return JSONResponse({"error": f"Uppladdning misslyckades: {get_error_message(e)}"}, status_code=500)

  logo_url = public_files.public_url(LOGOS_BUCKET, storage_path)
  failed = await _write_settings(ctx, {"logo_url": logo_url})
  if failed is not None:
    await public_files.remove(LOGOS_BUCKET, [storage_path])
    return failed

  if existing:
    await public_files.remove(LOGOS_BUCKET, [f"{ctx.company_id}/{name}" for name in existing])
  return JSONResponse({"data": {"logo_url": logo_url}})


@router.delete("/settings/logo", summary="Remove the company logo", response_model=None)
@with_route_context("settings.logo.delete", require_admin=True)
async def delete_logo(ctx: RouteContext) -> Response:
  # The row first: a refused write leaves the file its logo_url points at.
  failed = await _write_settings(ctx, {"logo_url": None})
  if failed is not None:
    return failed
  existing = await public_files.list_names(LOGOS_BUCKET, str(ctx.company_id))
  if existing:
    await public_files.remove(LOGOS_BUCKET, [f"{ctx.company_id}/{name}" for name in existing])
  return JSONResponse({"data": {"logo_url": None}})
