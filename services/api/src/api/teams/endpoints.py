"""Byrå routes (ports of src/app/api/byra/brand/**/route.ts and src/app/api/clients/**/route.ts, tenancy.api.01):

  GET/PATCH         /byra/brand            the byrå's brand profile; owner/admin edit the app name
  POST/DELETE       /byra/brand/logo       the byrå's brand logo (owner/admin)
  GET               /clients/landing       post-login landing decision (the byrå cockpit, else the start page)
  GET/PATCH/POST/DELETE /clients/signup-access  invite-only signup on the byrå's brand domain
  PUT               /clients/{company_id}/client-number  the byrå's customer number for a client (tenancy.api.05)
  POST              /clients/bank-switch/remind  ask clients to switch the bank connection (tenancy.api.05)

Team-scoped, not company-scoped: these routes authenticate the user (requireAuth) without an active company, because
byrå staff without a company of their own are the cockpit's primary persona. brands rows are ops-managed (no user
write policy), so the explicit owner/admin check on the caller's byrå team is the authorization for every write.
"""

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

import structlog
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from starlette.datastructures import UploadFile
from starlette.responses import Response

from api.bookkeeping import service as bookkeeping
from api.common.api_schemas._shared import Uuid
from api.common.api_schemas.tail import BrandAllowlistAddSchema, BrandAllowlistRemoveSchema, BrandSignupModeSchema, ByraBrandUpdateSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, RefineCtx, ZBool, ZodModel, safe_parse, zod_refine
from api.companies import branding, landing, public_files
from api.companies.http import RouteUser, require_auth
from api.companies.permissions import user_is_company_admin
from api.invoices import service as invoices
from api.logging import Logger
from api.models.user import User
from api.postgres import DBSession
from api.teams import byra
from api.teams.client_number import ClientNumberBodySchema
from api.transactions import service as banking

router = APIRouter(tags=["teams"])

_client_number_log: Logger = structlog.get_logger("api/clients/client-number")
_remind_log: Logger = structlog.get_logger("api/clients/bank-switch/remind")

NO_BRAND_PROFILE = "Ingen varumärkesprofil är aktiverad ännu."


def _js_iso(value: Any) -> Any:
  return value.isoformat() if hasattr(value, "isoformat") else value


async def _brand_row(session: DBSession, team_id: str, columns: str) -> Any:
  return (await session.execute(text(f"SELECT {columns} FROM brands WHERE team_id = CAST(:t AS uuid)"), {"t": team_id})).one_or_none()


# ── /byra/brand ──────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/byra/brand", summary="The byrå's brand profile", response_model=None)
async def get_byra_brand(route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  membership = await byra.get_byra_membership(route_session, user.id)
  if membership is None:
    return JSONResponse({"error": "Endast för byråteam."}, status_code=403)

  # Read directly, not through the cached resolver: the settings form must show what is stored now.
  try:
    async with route_session.begin_nested():
      brand = await _brand_row(route_session, membership.team_id, "domain, app_name, logo_url")
  except SQLAlchemyError:
    return JSONResponse({"error": "Kunde inte hämta varumärket."}, status_code=500)

  can_edit = membership.role in ("owner", "admin")
  if brand is None:
    return JSONResponse({"data": {"hasBrand": False, "domain": None, "appName": None, "logoUrl": None, "canEdit": can_edit}})
  return JSONResponse({"data": {"hasBrand": True, "domain": brand.domain, "appName": brand.app_name, "logoUrl": brand.logo_url, "canEdit": can_edit}})


@router.patch("/byra/brand", summary="Update the byrå's app name", response_model=None)
async def patch_byra_brand(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  access = await byra.require_byra_brand_access(route_session, user.id)
  if access.error_response is not None:
    return access.error_response
  try:
    body = await validate_body(request, ByraBrandUpdateSchema)
  except ValidationFailed as failed:
    return failed.response

  if await _brand_row(route_session, access.team_id, "id") is None:
    return JSONResponse({"error": NO_BRAND_PROFILE}, status_code=404)
  try:
    async with route_session.begin_nested():
      await route_session.execute(text("UPDATE brands SET app_name = :n WHERE team_id = CAST(:t AS uuid)"), {"n": body.appName, "t": access.team_id})
  except SQLAlchemyError:
    return JSONResponse({"error": "Kunde inte uppdatera varumärket."}, status_code=500)
  branding.clear_brand_cache()
  return JSONResponse({"data": {"app_name": body.appName}})


# ── /byra/brand/logo ─────────────────────────────────────────────────────────────────────────────────────────

LOGOS_BUCKET = "logos"
# Raster formats only, decided by the magic bytes: the logos bucket is public, and a scripted SVG on a public URL is
# a script-capable document. Files live under byra/{teamId}/ (company logos use {companyId}/).
LOGO_TYPE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


async def _purge_logo_files(team_id: str) -> None:
  prefix = f"byra/{team_id}"
  existing = await public_files.list_names(LOGOS_BUCKET, prefix)
  if existing:
    await public_files.remove(LOGOS_BUCKET, [f"{prefix}/{name}" for name in existing])


async def _set_logo_url(session: DBSession, team_id: str, url: str | None) -> bool:
  try:
    async with session.begin_nested():
      await session.execute(text("UPDATE brands SET logo_url = :u WHERE team_id = CAST(:t AS uuid)"), {"u": url, "t": team_id})
  except SQLAlchemyError:
    return False
  return True


async def _logo_access(session: DBSession, route_user: Any) -> tuple[User, str] | Response:
  user = await require_auth(session, route_user)
  if isinstance(user, Response):
    return user
  access = await byra.require_byra_brand_access(session, user.id)
  if access.error_response is not None:
    return access.error_response
  return user, access.team_id


@router.post("/byra/brand/logo", summary="Upload the byrå's brand logo", response_model=None)
async def upload_byra_logo(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  resolved = await _logo_access(route_session, route_user)
  if isinstance(resolved, Response):
    return resolved
  _, team_id = resolved
  if await _brand_row(route_session, team_id, "id") is None:
    return JSONResponse({"error": NO_BRAND_PROFILE}, status_code=404)

  form = await request.form()
  file = form.get("file")
  if not isinstance(file, UploadFile):
    return JSONResponse({"error": "Ingen fil angiven"}, status_code=400)
  if (file.size or 0) > invoices.LOGO_UPLOAD_MAX_BYTES:
    return JSONResponse({"error": f"Filen är för stor (max {invoices.LOGO_UPLOAD_MAX_MB} MB)."}, status_code=400)

  content = await file.read()
  detected = bookkeeping.detect_file_magic(content)
  extension = LOGO_TYPE_EXTENSIONS.get(detected) if detected else None
  if not detected or not extension:
    return JSONResponse({"error": "Otillåten filtyp. Tillåtna: PNG, JPG, WebP."}, status_code=400)
  # The timestamped name doubles as a cache-buster for the 60 s brand cache.
  storage_path = f"byra/{team_id}/logo-{int(datetime.now(UTC).timestamp() * 1000)}.{extension}"

  await _purge_logo_files(team_id)
  try:
    await public_files.upload(LOGOS_BUCKET, storage_path, content, detected)
  except Exception as e:
    return JSONResponse({"error": f"Uppladdning misslyckades: {get_error_message(e)}"}, status_code=500)

  url = public_files.public_url(LOGOS_BUCKET, storage_path)
  if not await _set_logo_url(route_session, team_id, url):
    return JSONResponse({"error": "Kunde inte uppdatera varumärket."}, status_code=500)
  branding.clear_brand_cache()
  return JSONResponse({"data": {"logo_url": url}})


@router.delete("/byra/brand/logo", summary="Remove the byrå's brand logo", response_model=None)
async def delete_byra_logo(route_session: DBSession, route_user: RouteUser) -> Response:
  resolved = await _logo_access(route_session, route_user)
  if isinstance(resolved, Response):
    return resolved
  _, team_id = resolved
  if await _brand_row(route_session, team_id, "id, logo_url") is None:
    return JSONResponse({"error": NO_BRAND_PROFILE}, status_code=404)
  await _purge_logo_files(team_id)
  if not await _set_logo_url(route_session, team_id, None):
    return JSONResponse({"error": "Kunde inte uppdatera varumärket."}, status_code=500)
  branding.clear_brand_cache()
  return JSONResponse({"data": {"logo_url": None}})


# ── /clients/landing ─────────────────────────────────────────────────────────────────────────────────────────


@router.get("/clients/landing", summary="Where the user lands after login", response_model=None)
async def clients_landing(
  request: Request,
  route_session: DBSession,
  route_user: RouteUser,
  host: Annotated[str | None, Query(description="The host the SPA is served on (window.location.host)")] = None,
) -> Response:
  """The host is the one the SPA names (it calls the API cross-origin, as GET /brand does), else the request's
  forwarded host, then its Host header, which is what Accounted's same-origin route read."""
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  if host is None:
    host = request.headers.get("x-forwarded-host")
  if host is None:
    host = request.headers.get("host") or ""
  destination = await landing.resolve_landing_destination(route_session, user.id, host)
  return JSONResponse({"data": {"destination": destination}})


# ── /clients/signup-access ───────────────────────────────────────────────────────────────────────────────────


def _envelope(code: str, message: str, message_en: str, status: int) -> JSONResponse:
  return JSONResponse({"error": {"code": code, "message": message, "message_en": message_en}}, status_code=status)


async def _signup_access(session: DBSession, route_user: Any, *, write: bool) -> tuple[User, byra.ByraMembership, branding.Brand] | Response:
  user = await require_auth(session, route_user)
  if isinstance(user, Response):
    return user
  membership = await byra.get_byra_membership(session, user.id)
  if membership is None:
    return _envelope(
      "FORBIDDEN", "Endast byråteam har åtkomst till registreringsinställningarna.", "Signup access settings are only available to byrå teams.", 403
    )
  if write and membership.role not in ("owner", "admin"):
    return _envelope(
      "FORBIDDEN", "Endast byråns ägare och administratörer kan ändra registreringsåtkomst.", "Only byrå owners and admins can change signup access.", 403
    )
  brand = await branding.resolve_brand_for_team(membership.team_id, session=session)
  if brand is None:
    return _envelope("NOT_FOUND", "Byrån har ingen egen domän ännu.", "The byrå has no white-label domain yet.", 404)
  return user, membership, brand


def _entry(row: Any) -> dict[str, Any]:
  return {"id": str(row.id), "email": row.email, "note": row.note, "created_at": _js_iso(row.created_at)}


@router.get("/clients/signup-access", summary="Signup mode and allowlist of the byrå's brand", response_model=None)
async def get_signup_access(route_session: DBSession, route_user: RouteUser) -> Response:
  access = await _signup_access(route_session, route_user, write=False)
  if isinstance(access, Response):
    return access
  _, membership, brand = access
  try:
    async with route_session.begin_nested():
      rows = (
        await route_session.execute(
          text("SELECT id, email, note, created_at FROM brand_signup_allowlist WHERE brand_id = CAST(:b AS uuid) ORDER BY created_at DESC"), {"b": brand.id}
        )
      ).all()
  except SQLAlchemyError:
    return _envelope("INTERNAL", "Kunde inte hämta listan.", "Could not load the list.", 500)
  return JSONResponse(
    {
      "data": {
        "brand": {"domain": brand.domain, "appName": brand.app_name, "signupMode": brand.signup_mode},
        "role": membership.role,
        "entries": [_entry(r) for r in rows],
      }
    }
  )


@router.patch("/clients/signup-access", summary="Switch the brand between open and invite-only signup", response_model=None)
async def patch_signup_access(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  access = await _signup_access(route_session, route_user, write=True)
  if isinstance(access, Response):
    return access
  _, _, brand = access
  try:
    body = await validate_body(request, BrandSignupModeSchema)
  except ValidationFailed as failed:
    return failed.response
  try:
    async with route_session.begin_nested():
      await route_session.execute(text("UPDATE brands SET signup_mode = :m WHERE id = CAST(:b AS uuid)"), {"m": body.signup_mode, "b": brand.id})
  except SQLAlchemyError:
    return _envelope("INTERNAL", "Kunde inte spara.", "Could not save.", 500)
  # The host-resolution cache holds the old mode for up to ~60 s: the gate on this instance flips now.
  branding.clear_brand_cache()
  return JSONResponse({"data": {"signupMode": body.signup_mode}})


@router.post("/clients/signup-access", summary="Add an email to the brand's signup allowlist", response_model=None)
async def add_signup_access(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  access = await _signup_access(route_session, route_user, write=True)
  if isinstance(access, Response):
    return access
  user, _, brand = access
  try:
    body = await validate_body(request, BrandAllowlistAddSchema)
  except ValidationFailed as failed:
    return failed.response
  note = body.note if "note" in body.model_fields_set else None
  try:
    async with route_session.begin_nested():
      row = (
        await route_session.execute(
          text("""
            INSERT INTO brand_signup_allowlist (brand_id, email, note, created_by) VALUES (CAST(:b AS uuid), :e, :n, :u)
            RETURNING id, email, note, created_at
          """),
          {"b": brand.id, "e": body.email, "n": note, "u": user.id},
        )
      ).one()
  except DBAPIError as e:
    if getattr(getattr(e.orig, "__cause__", None), "sqlstate", None) == "23505":
      return _envelope("CONFLICT", "E-postadressen finns redan i listan.", "That email is already on the list.", 409)
    return _envelope("INTERNAL", "Kunde inte lägga till.", "Could not add the email.", 500)
  return JSONResponse({"data": _entry(row)})


@router.delete("/clients/signup-access", summary="Remove an email from the brand's signup allowlist", response_model=None)
async def remove_signup_access(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  access = await _signup_access(route_session, route_user, write=True)
  if isinstance(access, Response):
    return access
  _, _, brand = access
  try:
    body = await validate_body(request, BrandAllowlistRemoveSchema)
  except ValidationFailed as failed:
    return failed.response
  try:
    async with route_session.begin_nested():
      await route_session.execute(
        text("DELETE FROM brand_signup_allowlist WHERE id = CAST(:id AS uuid) AND brand_id = CAST(:b AS uuid)"), {"id": body.id, "b": brand.id}
      )
  except SQLAlchemyError:
    return _envelope("INTERNAL", "Kunde inte ta bort.", "Could not remove the email.", 500)
  return JSONResponse({"data": {"removed": body.id}})


# ── /clients/{company_id}/client-number and /clients/bank-switch/remind (tenancy.api.05, ported early by
# tenancy.delta.01 for the byrå client list) ────────────────────────────────────────────────────────────────────


@router.put("/clients/{company_id}/client-number", summary="Set or clear the byrå's customer number for a client", response_model=None)
async def put_client_number(company_id: str, request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """The byrå sets, changes or clears its own customer number for one client company (crm#1279), from the Klienter
  list. Body `{client_number: string | null}`; an empty string clears it. Answers `{data: {company_id,
  client_number}}`. The caller must be an owner or admin of a byrå team, the roles that may create client companies,
  and the company one of that team's non-archived clients (404 otherwise, so other companies' existence does not
  leak). The write keeps the companies_update policy's condition (company admin, which team sync makes every byrå
  owner/admin): without it the update matches no row, a 403."""
  request_id = f"req_{uuid4()}"
  try:
    return await _put_client_number(company_id, request, route_session, route_user, request_id)
  except Exception as error:
    return error_response(error, _client_number_log, request_id=request_id)


async def _put_client_number(company_id: str, request: Request, session: DBSession, route_user: Any, request_id: str) -> Response:
  user = await require_auth(session, route_user)
  if isinstance(user, Response):
    return user

  membership = await byra.get_byra_membership(session, user.id)
  if membership is None or membership.role == "member":
    return error_response_from_code(
      "FORBIDDEN",
      _client_number_log,
      request_id=request_id,
      message_sv="Endast byråns ägare och administratörer kan ändra kundnummer.",
      message_en="Only the byrå's owners and admins can change customer numbers.",
    )

  if not safe_parse(Uuid, company_id).success:
    return error_response_from_code("NOT_FOUND", _client_number_log, request_id=request_id)

  try:
    body = await validate_body(request, ClientNumberBodySchema)
  except ValidationFailed as failed:
    return failed.response
  client_number = body.client_number

  # The read runs as the caller: companies_select admits only the companies they are a member of.
  client = (
    await session.execute(
      text("""
        SELECT id FROM companies
        WHERE id = CAST(:c AS uuid) AND team_id = CAST(:t AS uuid) AND archived_at IS NULL
          AND id IN (SELECT company_id FROM company_members WHERE user_id = :u)
      """),
      {"c": company_id, "t": membership.team_id, "u": user.id},
    )
  ).one_or_none()
  if client is None:
    return error_response_from_code("NOT_FOUND", _client_number_log, request_id=request_id)

  # companies_update (user_is_company_admin) matched no row: the caller is a team admin without the company admin
  # role in this client (a membership that predates the team sync).
  if not await user_is_company_admin(session, UUID(company_id), user.id):
    return error_response_from_code("FORBIDDEN", _client_number_log, request_id=request_id)
  updated = (
    await session.execute(
      text("""
        UPDATE companies SET byra_client_number = :n
        WHERE id = CAST(:c AS uuid) AND team_id = CAST(:t AS uuid)
        RETURNING id, byra_client_number
      """),
      {"n": client_number, "c": company_id, "t": membership.team_id},
    )
  ).one_or_none()
  if updated is None:
    return error_response_from_code("FORBIDDEN", _client_number_log, request_id=request_id)
  return JSONResponse({"data": {"company_id": str(updated.id), "client_number": updated.byra_client_number}})


class RemindSchema(ZodModel):
  # One client company to nudge.
  company_id: Uuid = OMIT
  # Every client company that has not switched yet.
  all: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "RemindSchema":
    ctx = RefineCtx()
    if (self.company_id is not None) == (self.all is True):
      ctx.add("Pass company_id or all: true, not both")
    ctx.done()
    return self


def _nudge_failure_code(outcome: str) -> str | None:
  """The error code a single nudge answers with, or None when it went."""
  match outcome:
    case "sent":
      return None
    case "recently_sent":
      return "BANK_SWITCH_RECENTLY_SENT"
    case "not_pending":
      return "BANK_SWITCH_NOT_PENDING"
    case "no_recipient":
      return "BANK_SWITCH_NO_RECIPIENT"
    case _:
      # not_configured, failed
      return "BANK_SWITCH_MAIL_FAILED"


@router.post("/clients/bank-switch/remind", summary="Ask client companies to switch their bank connection", response_model=None)
async def remind_bank_switch(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """A byrå asks its client to switch the bank connection. `{company_id}` mails one client's owners and admins the
  campaign announcement (at most once per 7 days per client); `{all: true}` does it for every client that has not
  switched yet and answers how many went. The caller must belong to a byrå team, the company must be one of that
  team's clients, and the caller must hold a write role in it (any company_members role but viewer), which the team
  sync grants every byrå member. Refused with a clear code while the campaign or its mails are off, so a byrå never
  presses a button that silently does nothing."""
  request_id = f"req_{uuid4()}"
  try:
    return await _remind_bank_switch(request, route_session, route_user, request_id)
  except Exception as error:
    return error_response(error, _remind_log, request_id=request_id)


async def _remind_bank_switch(request: Request, session: DBSession, route_user: Any, request_id: str) -> Response:
  user = await require_auth(session, route_user)
  if isinstance(user, Response):
    return user

  membership = await byra.get_byra_membership(session, user.id)
  if membership is None:
    return error_response_from_code(
      "FORBIDDEN",
      _remind_log,
      request_id=request_id,
      message_sv="Endast byråteam kan be sina kunder koppla banken.",
      message_en="Only byrå teams can ask their clients to connect the bank.",
    )

  try:
    body = await validate_body(request, RemindSchema)
  except ValidationFailed as failed:
    return failed.response

  campaign = banking.switch_campaign()
  if not campaign["on"]:
    return error_response_from_code("BANK_SWITCH_CAMPAIGN_OFF", _remind_log, request_id=request_id)
  if not banking.switch_mails_enabled():
    return error_response_from_code("BANK_SWITCH_MAILS_OFF", _remind_log, request_id=request_id)

  client_ids = [
    str(r.id)
    for r in (await session.execute(text("SELECT id FROM companies WHERE team_id = CAST(:t AS uuid) AND archived_at IS NULL"), {"t": membership.team_id})).all()
  ]
  # The write role: the caller's own membership in each client, viewer excluded.
  writable = {
    str(r.company_id)
    for r in (
      await session.execute(
        text("SELECT company_id, role FROM company_members WHERE user_id = :u AND company_id = ANY(CAST(:ids AS uuid[]))"),
        {"u": user.id, "ids": client_ids},
      )
    ).all()
    if r.role != "viewer"
  }

  now = datetime.now(UTC)

  if body.company_id is not None:
    if body.company_id not in client_ids:
      return error_response_from_code("NOT_FOUND", _remind_log, request_id=request_id)
    if body.company_id not in writable:
      return error_response_from_code("FORBIDDEN", _remind_log, request_id=request_id)
    states = await banking.switch_states_for_companies(session, [body.company_id], now=now)
    result = await banking.send_byra_nudge(session, company_id=body.company_id, state=states.get(body.company_id), now=now)
    failure = _nudge_failure_code(result["outcome"])
    if failure:
      details = {"last_sent_at": result["last_sent_at"]} if result.get("last_sent_at") else UNDEFINED
      return error_response_from_code(failure, _remind_log, request_id=request_id, details=details)
    return JSONResponse({"data": {"outcome": result["outcome"], "recipients": result["recipients"]}})

  targets = [company_id for company_id in client_ids if company_id in writable]
  states = await banking.switch_states_for_companies(session, targets, now=now)
  summary = {"sent": 0, "recently_sent": 0, "no_recipient": 0, "not_pending": 0, "failed": 0}
  for company_id in targets:
    state = states.get(company_id)
    if not state or state["state"] != "pending":
      summary["not_pending"] += 1
      continue
    result = await banking.send_byra_nudge(session, company_id=company_id, state=state, now=now)
    outcome = result["outcome"]
    if outcome in ("sent", "recently_sent", "no_recipient", "not_pending"):
      summary[outcome] += 1
    else:
      summary["failed"] += 1
  return JSONResponse({"data": summary})
