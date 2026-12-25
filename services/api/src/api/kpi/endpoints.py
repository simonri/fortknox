"""The KPI page's saved layout (port of src/app/api/kpi/preferences/route.ts), company-scoped in extension_data."""

import re
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.common.js_json import js_stringify
from api.common.route_context import RouteContext, with_route_context
from api.common.sparse_patch import sparse_patch_body
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZodModel
from api.reports.endpoints import plain_error, user_error
from api.reports.kpi_definitions import merge_with_defaults

router = APIRouter(tags=["kpi"])

_EXTENSION_ID = "core/kpi"
_KEY = "preferences"
_ACCOUNT = re.compile(r"[0-9]{4}")


class UpdateKpiPreferencesSchema(ZodModel):
  """No defaults: those belong to the read path, and the route has to tell "set this" from "said nothing"."""

  visibleKpis: list[str] = OMIT
  kpiOrder: list[str] = OMIT
  accountOverrides: dict[str, list[str]] = OMIT
  showMonthlyTable: bool = OMIT


async def _stored(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  value = (
    await session.execute(
      text("SELECT value FROM extension_data WHERE company_id = CAST(:c AS uuid) AND extension_id = :e AND key = :k"),
      {"c": str(company_id), "e": _EXTENSION_ID, "k": _KEY},
    )
  ).scalar_one_or_none()
  return merge_with_defaults(value or {})


@router.get("/kpi/preferences", summary="The company's KPI layout", response_model=None)
@with_route_context("kpi.preferences.get")
async def get_kpi_preferences(ctx: RouteContext) -> Response:
  return JSONResponse({"data": await _stored(ctx.session, ctx.company_id)})


@router.put("/kpi/preferences", summary="Save the settings sent, over the stored KPI layout", response_model=None)
@with_route_context("kpi.preferences.update", require_write=True)
async def update_kpi_preferences(request: Request, ctx: RouteContext) -> Response:
  try:
    prefs = await validate_body(request, sparse_patch_body(UpdateKpiPreferencesSchema))
  except ValidationFailed as failed:
    return failed.response
  for kpi_id, accounts in (prefs.get("accountOverrides") or {}).items():
    for account in accounts:
      if not _ACCOUNT.fullmatch(account):
        return plain_error(f'Invalid account number "{account}" in {kpi_id}: must be 4 digits', 400)

  # Merged over what is stored, not over the defaults: a setting the caller did not send keeps its value. user_id only says
  # who wrote last.
  merged = {**await _stored(ctx.session, ctx.company_id), **prefs}
  try:
    async with ctx.session.begin_nested():
      saved = await ctx.session.execute(
        text("""
          INSERT INTO extension_data (user_id, company_id, extension_id, key, value)
          VALUES (CAST(:u AS uuid), CAST(:c AS uuid), :e, :k, CAST(:v AS jsonb))
          ON CONFLICT (company_id, extension_id, key) DO UPDATE SET user_id = EXCLUDED.user_id, value = EXCLUDED.value
          RETURNING value
        """),
        {"u": str(ctx.user.id), "c": str(ctx.company_id), "e": _EXTENSION_ID, "k": _KEY, "v": js_stringify(merged)},
      )
      return JSONResponse({"data": saved.scalar_one()})
  except SQLAlchemyError as error:
    return user_error(error)
