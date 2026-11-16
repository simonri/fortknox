"""The settings Företag panel's company profile (tenancy.web.01, porting CompanyProfileSection and
InvoicePaymentAccountsSettings early):

  GET  /company/profile           the active company's cached Bolagsuppgifter: tic_snapshot, tic_snapshot_fetched_at,
                                  org_number (the panels' browser Supabase read of the companies row)
  POST /company/profile/refresh   refreshCompanyProfileAction (src/lib/company/tic-refresh.ts) as a route: persist the
                                  corrected org number and fetch the profile live; answers the action's result shape

Accounted read the companies row in the browser under the companies SELECT policy (caller_is_company_member) and
called the server action with the panel's company id. Both act on the active company here, which the route context
has already checked the caller is a current member of; the panel's company was the active one.
"""

from datetime import date, datetime
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.responses import Response

from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.companies import tic_refresh
from api.companies.router import router


def _iso(value: Any) -> Any:
  """A timestamptz as PostgREST's JSON spelled it (ISO 8601 with the offset)."""
  return value.isoformat() if isinstance(value, datetime | date) else value


@router.get("/company/profile", summary="The active company's cached Bolagsuppgifter", response_model=None)
@with_route_context("company.profile")
async def company_profile(ctx: RouteContext) -> Response:
  row = (
    (
      await ctx.session.execute(
        text("SELECT tic_snapshot, tic_snapshot_fetched_at, org_number FROM companies WHERE id = :c AND archived_at IS NULL"),
        {"c": ctx.company_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  if row is None:
    # maybeSingle() on no visible row: data null.
    return JSONResponse({"data": None})
  return JSONResponse({"data": {key: _iso(value) for key, value in row.items()}})


@router.post("/company/profile/refresh", summary="Fetch the active company's Bolagsuppgifter live", response_model=None)
@with_route_context("company.profile_refresh")
async def refresh_company_profile(request: Request, ctx: RouteContext) -> Response:
  try:
    body = json_parse(await request.body())
  except ValueError:
    body = None
  org_number = body.get("orgNumber") if isinstance(body, dict) else None
  # The action took orgNumberRaw: string; anything else normalizes to nothing, the action's org_number_invalid.
  result = await tic_refresh.refresh_company_profile(ctx.session, ctx.user.id, ctx.company_id, org_number if isinstance(org_number, str) else "")
  return JSONResponse(result.to_wire())
