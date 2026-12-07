"""The server halves of tenancy's pages (tenancy.web.01): what Accounted's server components and server actions read
or did before rendering, as routes the TanStack pages call.

  POST /company/switch           src/app/api/company/switch/route.ts (tenancy.api.05, ported early by tenancy.delta.07
                                 for switch-client.ts at the pin): the active company and the start page to land on
  POST /select-company           src/app/(onboarding)/select-company/page.tsx: invite recovery, then the BankID
                                 engagements not yet in Fortknox, or where to go when there is nothing to choose
  POST /company/new/context      src/app/companies/new/page.tsx: ensure_user_team (the personal team a new company
                                 binds to), whether the SCB name search is on, and the user id the journey takes

All three authenticate the user only (requireAuth, as the pages did with supabase.auth.getUser()): a user without a
company reaches them.
"""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.responses import Response

from api.common.errors import error_response_from_code
from api.common.js_json import json_parse
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.common.validate import ValidationFailed, validate_json
from api.common.zod import OMIT, ZodModel, ZString, uuid
from api.companies.active_company import CompanyContextError
from api.companies.context import set_active_company
from api.companies.http import RouteUser, require_auth
from api.companies.pending_invites import accept_pending_invite_by_token, has_pending_invite_for_email
from api.companies.router import router
from api.companies.start_page_server import resolve_start_path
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


# The switch route's codes, not yet in the generated registry (platform.delta.06 regenerates it from the pinned
# structured-errors.ts): status and messages as the pin registers them.
_SWITCH_ERRORS: dict[str, tuple[int, str, str]] = {
  "COMPANY_SWITCH_NOT_MEMBER": (403, "Du har inte tillgång till detta företag.", "You are not a member of this company."),
  "COMPANY_SWITCH_LOCKED": (
    403,
    "Företaget är pausat för ditt konto. Be ägaren uppgradera till betald plan.",
    "The company is paused for your account until the owner upgrades to a paid plan.",
  ),
  "COMPANY_SWITCH_PERSIST_FAILED": (500, "Företagsbytet kunde inte sparas. Försök igen.", "The active company could not be saved."),
}

switch_log = create_logger("api/company/switch")


def _switch_refusal(code: str, request_id: str) -> JSONResponse:
  status, message_sv, message_en = _SWITCH_ERRORS[code]
  return error_response_from_code(code, status=status, request_id=request_id, message_sv=message_sv, message_en=message_en)


@router.post("/company/switch", summary="Switch the active company", response_model=None)
async def switch_active_company(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """Make `company_id` the signed-in user's active company, for every company switch in the browser
  (lib/company/switch-client.ts). Answers {data: {company_id, start_path}}, start_path being the person's start page
  in that company ('/' when they chose none or it could not be read); a refusal is COMPANY_SWITCH_NOT_MEMBER or
  COMPANY_SWITCH_LOCKED (403), a failed or unverified write COMPANY_SWITCH_PERSIST_FAILED (500, retryable), and 401
  when signed out. requireAuth only: the request replaces the active company, so it must not depend on the current
  one; set_active_company checks the membership and the seat gate of the target company itself."""
  request_id = f"req_{uuid4()}"
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  try:
    body = validate_json(await _json_body(request), CompanySwitchSchema, operation="company.switch")
  except ValidationFailed as failed:
    return failed.response
  company_id = body.company_id

  try:
    async with route_session.begin_nested():
      await set_active_company(route_session, user.id, company_id)
  except PortStub:
    raise
  except Exception as err:
    if isinstance(err, CompanyContextError) and err.code == "not_member":
      return _switch_refusal("COMPANY_SWITCH_NOT_MEMBER", request_id)
    if isinstance(err, CompanyContextError) and err.code == "company_locked":
      return _switch_refusal("COMPANY_SWITCH_LOCKED", request_id)
    # A failed or unverified user_preferences write, or anything unexpected: retryable, and never reported as missing
    # access.
    switch_log.error("active company switch failed", err, {"requestId": request_id, "userId": str(user.id), "companyId": company_id})
    return _switch_refusal("COMPANY_SWITCH_PERSIST_FAILED", request_id)

  start_path = await resolve_start_path(route_session, user.id, company_id)
  return JSONResponse({"data": {"company_id": company_id, "start_path": start_path}})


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
