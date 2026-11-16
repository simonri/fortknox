"""Byrå routes (ports of src/app/api/byra/brand/**/route.ts and src/app/api/clients/**/route.ts, tenancy.api.01):

  GET/PATCH         /byra/brand            the byrå's brand profile; owner/admin edit the app name
  POST/DELETE       /byra/brand/logo       the byrå's brand logo (owner/admin)
  GET               /clients               the byrå cockpit: one row per client company
  GET               /clients/landing       post-login landing decision
  GET/PATCH/POST/DELETE /clients/signup-access  invite-only signup on the byrå's brand domain

Team-scoped, not company-scoped: these routes authenticate the user (requireAuth) without an active company, because
byrå staff without a company of their own are the cockpit's primary persona. brands rows are ops-managed (no user
write policy), so the explicit owner/admin check on the caller's byrå team is the authorization for every write.
"""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from starlette.datastructures import UploadFile
from starlette.responses import Response

from api.bookkeeping import service as bookkeeping
from api.common.api_schemas.tail import BrandAllowlistAddSchema, BrandAllowlistRemoveSchema, BrandSignupModeSchema, ByraBrandUpdateSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.companies import branding, landing, public_files
from api.companies.http import RouteUser, require_auth
from api.invoices import service as invoices
from api.models.user import User
from api.postgres import DBSession
from api.teams import byra

router = APIRouter(tags=["teams"])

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


# ── /clients ─────────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/clients", summary="The byrå cockpit's client list", response_model=None)
@with_route_context("clients.list")
async def list_clients(ctx: RouteContext) -> Response:
  overview = await byra.fetch_client_overview(ctx.session, ctx.user.id)
  if overview is None:
    return error_response_from_code(
      "FORBIDDEN",
      ctx.log,
      request_id=ctx.request_id,
      reason="not a byrå team member",
      message_sv="Klientlistan är endast tillgänglig för byråteam.",
      message_en="The client list is only available to byrå team members.",
    )
  return JSONResponse(jsonable_encoder({"data": {"team": overview.team, "role": overview.role, "clients": overview.clients}}))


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
