"""The server halves of tenancy's pages (tenancy.web.01): what Accounted's server components and server actions read
or did before rendering, as routes the TanStack pages call.

  POST /company/switch           switchCompany (src/lib/company/actions.ts), the action performCompanySwitch called
  POST /select-company           src/app/(onboarding)/select-company/page.tsx: invite recovery, then the BankID
                                 engagements not yet in Fortknox, or where to go when there is nothing to choose
  POST /company/new/context      src/app/companies/new/page.tsx: ensure_user_team (the personal team a new company
                                 binds to), whether the SCB name search is on, and the user id the journey takes

All three authenticate the user only (requireAuth, as the pages did with supabase.auth.getUser()): a user without a
company reaches them.
"""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.responses import Response

from api.common.js_json import json_parse
from api.common.validate import ValidationFailed, validate_json
from api.common.zod import OMIT, ZodModel, ZString, uuid
from api.companies.create_company import switch_company
from api.companies.http import RouteUser, require_auth
from api.companies.pending_invites import accept_pending_invite_by_token, has_pending_invite_for_email
from api.companies.router import router
from api.company_lookup import service as company_lookup
from api.parties import service as parties
from api.postgres import DBSession
from api.teams.service import ensure_user_team

# select-company/page.tsx ENRICHMENT_TTL_DAYS: older BankID enrichment is flagged stale in the picker.
ENRICHMENT_TTL_DAYS = 7


async def _json_body(request: Request) -> Any:
  raw = await request.body()
  if not raw.strip():
    return {}
  try:
    return json_parse(raw)
  except (ValueError, RecursionError) as e:
    raise ValidationFailed(JSONResponse({"error": "Invalid JSON in request body", "type": "validation_error"}, status_code=400)) from e


# ── POST /company/switch ─────────────────────────────────────────────────────────────────────────────────────


class CompanySwitchSchema(ZodModel):
  company_id: Annotated[ZString, uuid()]


# switchCompany's error codes as statuses; the body carries the code performCompanySwitch hands its caller.
_SWITCH_STATUS = {"Unauthorized": 401, "not_member": 403, "company_locked": 403, "persist_failed": 500}


@router.post("/company/switch", summary="Switch the active company", response_model=None)
async def switch_active_company(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  try:
    body = validate_json(await _json_body(request), CompanySwitchSchema, operation="company.switch")
  except ValidationFailed as failed:
    return failed.response
  result = await switch_company(route_session, user.id, body.company_id)
  error = result.get("error")
  if error is not None:
    return JSONResponse({"error": error}, status_code=_SWITCH_STATUS.get(error, 500))
  return JSONResponse({"data": {}})


# ── POST /select-company ─────────────────────────────────────────────────────────────────────────────────────


class SelectCompanySchema(ZodModel):
  # The gnubok-invite-token cookie's value: the API is another origin, so the page sends what it holds.
  invite_token: ZString = OMIT
  # The page's ?choose= ("Lägg till företag"): any non-empty value.
  choose: ZString = OMIT


def _is_stale(timestamp: datetime | None, now: datetime) -> bool:
  if timestamp is None:
    return False
  return now - timestamp > timedelta(days=ENRICHMENT_TTL_DAYS)


@router.post("/select-company", summary="The /select-company page's decision", response_model=None)
async def select_company(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  try:
    body = validate_json(await _json_body(request), SelectCompanySchema, operation="select_company")
  except ValidationFailed as failed:
    return failed.response
  invite_token = body.invite_token
  choose = body.choose

  # Invite recovery, same as /onboarding: a missed acceptance is retried before the user is funnelled into creating a
  # company.
  if invite_token and await accept_pending_invite_by_token(route_session, user.id, user.email, invite_token):
    return JSONResponse({"data": {"redirect": "/"}})

  memberships = (
    await route_session.execute(
      text("""
        SELECT c.id, c.org_number, c.archived_at
        FROM company_members m JOIN companies c ON c.id = m.company_id
        WHERE m.user_id = :u
      """),
      {"u": user.id},
    )
  ).all()
  full_name = (await route_session.execute(text("SELECT full_name FROM profiles WHERE id = :u"), {"u": user.id})).one_or_none()
  enrichment = (
    await route_session.execute(text("SELECT company_roles, created_at, updated_at FROM bankid_enrichment WHERE user_id = :u"), {"u": user.id})
  ).one_or_none()
  has_pending_invite = await has_pending_invite_for_email(route_session, user.email) if user.email else False

  member_companies = [m for m in memberships if m.archived_at is None]

  # profile?.full_name?.split(' ')[0] ?? null
  first_name = full_name.full_name.split(" ")[0] if full_name is not None and full_name.full_name is not None else None

  # Engagements in companies that still exist and are not the user's yet. Struck-off, merged and dissolved companies
  # keep their last board in the register for good, so they are dropped on the company's status (crm#1034). Other
  # accounts can independently use the same organisation number.
  candidates = company_lookup.addable_engagements(enrichment.company_roles if enrichment is not None else None, [c.org_number for c in member_companies])

  enrichment_timestamp = (enrichment.updated_at or enrichment.created_at) if enrichment is not None else None
  enrichment_stale = _is_stale(enrichment_timestamp, datetime.now(UTC))

  if not candidates:
    return JSONResponse({"data": {"redirect": "/onboarding" if choose or not member_companies else "/"}})

  return JSONResponse(
    {
      "data": {
        "redirect": None,
        "firstName": first_name,
        "roles": candidates,
        "enrichmentStale": enrichment_stale,
        "hasPendingInvite": has_pending_invite,
      }
    }
  )


# ── POST /company/new/context ────────────────────────────────────────────────────────────────────────────────


@router.post("/company/new/context", summary="The add-a-company journey's team and search flag", response_model=None)
async def new_company_context(route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  # Deterministic personal-team attachment (WL-08): a consultant's new private company never lands on their byrå team;
  # byrå client creation binds its team explicitly via /companies/new-client.
  team_id = await ensure_user_team(route_session, user.id)
  return JSONResponse({"data": {"userId": str(user.id), "teamId": str(team_id), "companySearchEnabled": parties.is_scb_configured()}})
