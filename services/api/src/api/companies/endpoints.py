# ruff: noqa: A002, TRY400, E501 (the `id` path parameter keeps Accounted's [id]; failures are logged with their message as the TS did; Swedish messages stay on one line)
"""Company routes (ports of src/app/api/company/**/route.ts, tenancy.api.01; at the f55bc8614 pin by tenancy.delta.01):

  GET    /company                              the caller's companies (owned / archived filters)
  POST   /company/check-org-number             "you already have it" note for an org number (body: org_number)
  GET    /company/search                       SCB name search for the onboarding picker
  GET    /company/current                      the active company id (never cached)
  PATCH  /company/current                      accounting framework / legal-form correction (owner/admin)
  POST   /company/{id}/delete                  soft delete (archive) by the owner
  GET    /company/{id}/migration-reset         reset eligibility preview
  POST   /company/{id}/migration-reset         reset execution
  GET    /company/{id}/migration-reset/archive read-only ZIP of the retained source company

The member and invitation routes are in api.companies.members_endpoints, the settings routes in settings_endpoints and
peppol_endpoints; this router includes them.
"""

import json
import re
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from api.billing import service as billing
from api.common.api_schemas._shared import Uuid
from api.common.api_schemas.enums import AccountingFrameworkSchema, EntityTypeSchema
from api.common.api_schemas.tail import CheckOrgNumberBodySchema, CompanyMigrationResetSchema, CompanySearchQuerySchema
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.file_response import StreamedBodyHooks, file_response, streamed_body
from api.common.http import private_no_store
from api.common.invariants.org_number import normalize_org_number
from api.common.logger import create_logger
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZBool, ZodModel, ZString, compile_js_regex, max_len, min_len, transform
from api.companies import (
  brand_endpoints,
  collections_settings_endpoints,
  company_policy_endpoints,
  company_settings_endpoints,
  entity_type_change,
  members_endpoints,
  page_endpoints,
  peppol_endpoints,
  profile_endpoints,
  settings_endpoints,
)
from api.companies.accounting_framework import company_default_framework, list_fiscal_year_frameworks, pick_current_fiscal_year
from api.companies.accounting_framework_change import AccountingFrameworkChangeInput, change_accounting_framework
from api.companies.active_company import get_active_company_id
from api.companies.company_copies import order_company_copies
from api.companies.entity_type import is_entity_type, is_entity_type_creatable, supports_accounting_framework
from api.companies.http import RouteUser, require_auth
from api.companies.router import router
from api.company_lookup import service as company_lookup
from api.events import bus as events
from api.events.types import CompanyDeleted, event
from api.mail import service as mail_service
from api.migration_providers import service as migration_service
from api.parties import service as parties
from api.postgres import DBSession
from api.reports import full_archive_export
from api.settings import Environment, settings

# The member, settings and Peppol route files register on the same router (api.companies.router).
_ROUTE_FILES = (
  brand_endpoints,
  members_endpoints,
  settings_endpoints,
  collections_settings_endpoints,
  company_policy_endpoints,
  company_settings_endpoints,
  peppol_endpoints,
  page_endpoints,
  profile_endpoints,
)

log = create_logger("api/company/delete")

COMPANY_COOKIE = "gnubok-company-id"


def _http_only_cookie_options(max_age: int) -> dict[str, Any]:
  """lib/supabase/cookie-options.ts httpOnlyCookieOptions (expiredCookieOptions is max_age 0): HttpOnly, SameSite=Lax,
  Secure in production, as every server-set cookie here is written (api.auth.proxy). The per-request https rule of
  shouldUseSecureCookies comes with auth's port of cookie-options.ts."""
  return {"path": "/", "httponly": True, "secure": settings.ENV == Environment.production, "samesite": "lax", "max_age": max_age}


def _js_iso(value: datetime) -> str:
  return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _error_text(error: Any) -> Any:
  return get_error_message(error)


# ── GET /company ─────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/company", summary="List the caller's companies", response_model=None)
async def list_companies(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  owned_only = request.query_params.get("owned") == "true"
  # ?archived=true has no effect, as in Accounted: companies_select (id IN user_company_ids()) hid archived
  # companies from the !inner join even when the route asked for them (FOLLOWUPS).
  try:
    async with route_session.begin_nested():
      rows = (
        await route_session.execute(
          text(f"""
            SELECT c.id, c.name, c.archived_at, cm.role
            FROM company_members cm JOIN companies c ON c.id = cm.company_id
            WHERE cm.user_id = :u
              {"AND cm.role = 'owner'" if owned_only else ""}
              AND c.archived_at IS NULL
          """),
          {"u": user.id},
        )
      ).all()
  except SQLAlchemyError as e:
    return JSONResponse({"error": _error_text(e)}, status_code=500)
  return JSONResponse(
    jsonable_encoder(
      {"data": [{"id": r.id, "name": r.name, "archived_at": r.archived_at.isoformat() if r.archived_at else None, "role": r.role} for r in rows]}
    )
  )


# ── GET /company/check-org-number ────────────────────────────────────────────────────────────────────────────


@router.post("/company/check-org-number", summary="Check whether the caller already has a company with an org number", response_model=None)
async def check_org_number(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """A read sent as POST: a sole trader's org number is the owner's personnummer, and a query string is copied into
  request logs. Returns the live companies with that org number the caller is a member of, as
  `{ id, name, role, created_at }` (display name, the caller's role there), oldest first: a user can hold several
  copies of one company, and the onboarding stop lists them as a choice. Nothing about other accounts leaves the
  server. A soft "you already have it" note, not a uniqueness gate."""
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  try:
    body = await validate_body(request, CheckOrgNumberBodySchema)
  except ValidationFailed as failed:
    return failed.response

  canonical = normalize_org_number(body.org_number)
  if not canonical:
    # Malformed input is not a duplicate of anything by definition.
    return JSONResponse({"data": {"exists": False, "companies": []}})

  # The caller's own memberships, each with its company (a membership whose company does not match is left out).
  try:
    async with route_session.begin_nested():
      rows = (
        await route_session.execute(
          text("""
            SELECT c.id, c.name, c.created_at, cm.role, cs.company_name
            FROM company_members cm
            JOIN companies c ON c.id = cm.company_id
            LEFT JOIN company_settings cs ON cs.company_id = c.id
            WHERE cm.user_id = :u AND c.org_number = :o AND c.archived_at IS NULL
          """),
          {"o": canonical, "u": user.id},
        )
      ).all()
  except SQLAlchemyError as e:
    return JSONResponse({"error": _error_text(e)}, status_code=500)
  ordered = order_company_copies(rows, created_at=lambda r: r.created_at, row_id=lambda r: str(r.id))
  companies = [
    {
      "id": str(r.id),
      "name": (r.company_name or "").strip() or r.name,
      "role": r.role,
      "created_at": r.created_at.isoformat() if r.created_at else None,
    }
    for r in ordered
  ]
  return JSONResponse({"data": {"exists": len(companies) > 0, "companies": companies}})


# ── GET /company/search ──────────────────────────────────────────────────────────────────────────────────────

# Digits are an orgnr: that path is the TIC lookup, not a register scan.
_ORG_NUMBER_QUERY = compile_js_regex(r"^[\d\s-]+$")


@router.get("/company/search", summary="Search SCB's register by company name", response_model=None)
async def search_companies(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  request_id = f"req_{uuid4()}"
  search_log = create_logger("company.search", {"requestId": request_id})
  try:
    query = validate_query(request.query_params, CompanySearchQuerySchema, log=None, operation="company.search")
  except ValidationFailed as failed:
    return failed.response
  q = query.q

  if _ORG_NUMBER_QUERY.search(q):
    return error_response_from_code("VALIDATION_ERROR", request_id=request_id, reason="q must be a company name, not a number")
  if not parties.is_scb_configured():
    return error_response_from_code("SCB_NOT_CONFIGURED", request_id=request_id)

  # A sole trader's firm is listed only when it is the caller's own: its org number is the owner's personnummer, so a
  # name match is no proof of whose firm it is (crm#1456). Everyone else's firm stays out of the response.
  try:
    # In turn, not gathered as in Accounted: SCB failing first would leave this read running on the request's session.
    own_hash = await company_lookup.own_personal_number_hash(route_session, user.id)
    result = await parties.scb_search_by_name(q, include_sole_traders=True)
    candidates = company_lookup.offerable_search_hits(
      [company_lookup.to_company_suggestion(c) for c in result.candidates],
      lambda s: (s.get("orgNumber"), s.get("legalEntityType")),
      own_hash,
    )
    suggestions = candidates[: company_lookup.COMPANY_SUGGEST_MAX]
    return JSONResponse({"data": {"suggestions": suggestions, "truncated": result.truncated or len(candidates) > company_lookup.COMPANY_SUGGEST_MAX}})
  except Exception as err:
    search_log.warn(
      "scb search failed",
      {"status": err.status if isinstance(err, parties.ScbApiError) else None, "message": str(err)},
    )
    return error_response_from_code("SCB_LOOKUP_FAILED", request_id=request_id)


# ── /company/accounting-framework ────────────────────────────────────────────────────────────────────────────


@router.get("/company/accounting-framework", summary="The K2/K3 framework of every räkenskapsår", response_model=None)
@with_route_context("company.accounting_framework.list")
async def list_accounting_frameworks(ctx: RouteContext) -> Response:
  """The K2/K3 framework of every räkenskapsår of the active company (oldest first), the year a change applies to by
  default (the one running today) and the company default the next new year starts from. The settings form reads it;
  changes go through PATCH /company/current. Ported early by tenancy.delta.03 (tenancy.api.05's route) for the
  settings form at the pin."""
  years = await list_fiscal_year_frameworks(ctx.session, ctx.company_id)
  company_framework = await company_default_framework(ctx.session, ctx.company_id)
  current = pick_current_fiscal_year(years, today_iso_stockholm())
  return JSONResponse({"data": {"years": years, "current_fiscal_period_id": current["id"] if current else None, "company_framework": company_framework}})


# ── /company/current ─────────────────────────────────────────────────────────────────────────────────────────


@router.get("/company/current", summary="The active company id", response_model=None)
async def get_current_company(route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return private_no_store(user)
  company_id = await get_active_company_id(route_session, user.id)
  return private_no_store(JSONResponse({"companyId": str(company_id) if company_id else None}))


_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")


class CurrentCompanyPatchSchema(ZodModel):
  """PATCH /company/current: the K2 / K3 framework of a räkenskapsår (with what BFNAR 2012:4 asks of a switch from K3
  to K2) and the legal-form correction (company_settings fields go to /settings)."""

  accounting_framework: AccountingFrameworkSchema = OMIT
  # The räkenskapsår the framework applies to. Omitted: the year running today; later years that only followed this
  # one move with it.
  fiscal_period_id: Uuid = OMIT
  # BFNAR 2012:4 punkt 3: why the company leaves K3 for K2; printed in a note.
  framework_change_reason: Annotated[ZString, max_len(2000), transform(lambda v: _CONTROL_CHARACTERS.sub("", v))] | None = OMIT
  # Whether the company applied a K2 regelverk before (BFNAR 2012:4 punkt 2).
  previously_applied_k2: ZBool | None = OMIT
  # The stated reasons are särskilda skäl, not tax reasons.
  special_reasons_confirmed: ZBool | None = OMIT
  # The framework the previous årsredovisning was prepared under (none: no previous årsredovisning), when no reliable
  # record of it exists.
  previous_year_framework: Literal["k2", "k3", "none"] | None = OMIT
  # Legal-form correction for a company whose books are still empty (correct_company_entity_type).
  entity_type: EntityTypeSchema = OMIT


ENTITY_TYPE_CHANGE_ERRORS: dict[str, tuple[int, str]] = {
  "ENTITY_TYPE_CHANGE_FORBIDDEN": (403, "Endast företagets ägare kan ändra företagsform."),
  "ENTITY_TYPE_CHANGE_NOT_FOUND": (404, "Företaget kunde inte hittas"),
  "ENTITY_TYPE_CHANGE_UNSUPPORTED": (400, "Företagsformen stöds inte."),
  "ENTITY_TYPE_CHANGE_BOOKS_NOT_EMPTY": (
    409,
    "Företagsformen kan bara ändras innan bokföringen har börjat: det finns redan verifikat eller fakturor. Kontakta support för en granskad ändring.",
  ),
  "ENTITY_TYPE_CHANGE_CONFIGURED_ACCOUNTS": (
    409,
    "Företagsformen kan bara ändras innan konteringsregler, dimensionsregler eller budgetbelopp har skapats: ta bort dem först.",
  ),
  "ENTITY_TYPE_CHANGE_CUSTOM_ACCOUNTS": (
    409,
    "Företagsformen kan bara ändras när kontoplanen bara innehåller de förvalda kontona: ta bort egna konton först.",
  ),
}


async def _company_row(ctx: RouteContext) -> dict[str, Any] | None:
  row = (await ctx.session.execute(text("SELECT id, accounting_framework, entity_type FROM companies WHERE id = :c"), {"c": ctx.company_id})).one_or_none()
  return {"id": str(row.id), "accounting_framework": row.accounting_framework, "entity_type": row.entity_type} if row else None


@router.patch("/company/current", summary="Update the active company's framework or legal form", response_model=None)
# companies is writable by owner/admin only (user_is_company_admin).
@with_route_context("company.update_current", require_admin=True)
async def patch_current_company(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, CurrentCompanyPatchSchema)
  except ValidationFailed as failed:
    return failed.response
  fields = body.model_fields_set
  wants_framework = "accounting_framework" in fields and body.accounting_framework is not None
  wants_entity_type = "entity_type" in fields and body.entity_type is not None

  if wants_framework or wants_entity_type:
    company = (await ctx.session.execute(text("SELECT entity_type, accounting_framework FROM companies WHERE id = :c"), {"c": ctx.company_id})).one_or_none()
    if company is None:
      return JSONResponse({"error": "Företaget kunde inte hittas"}, status_code=404)
    # Judge the (form, framework) pair the row will hold after this request, not the form it holds now.
    resulting_entity_type = body.entity_type if wants_entity_type else company.entity_type
    resulting_framework = body.accounting_framework if wants_framework else company.accounting_framework
    if resulting_framework == "k3" and not (is_entity_type(resulting_entity_type) and supports_accounting_framework(resulting_entity_type, "K3")):
      return JSONResponse(
        {
          "error": "Företagsformen kan inte ändras medan K3 är valt: välj K2 först, eller skicka accounting_framework tillsammans med företagsformen."
          if wants_entity_type and not wants_framework
          else "K3 (BFNAR 2012:1) kan bara väljas av ett aktiebolag; en ekonomisk förening upprättar årsredovisningen enligt K2 och övriga företagsformer upprättar årsbokslut."
        },
        status_code=400,
      )

  def framework_input() -> AccountingFrameworkChangeInput:
    assert body.accounting_framework is not None
    return AccountingFrameworkChangeInput(
      framework=body.accounting_framework,
      fiscal_period_id=UUID(body.fiscal_period_id) if "fiscal_period_id" in fields else None,
      change_reason=body.framework_change_reason if "framework_change_reason" in fields else None,
      previously_applied_k2=body.previously_applied_k2 if "previously_applied_k2" in fields else None,
      special_reasons_confirmed=body.special_reasons_confirmed if "special_reasons_confirmed" in fields else None,
      previous_year_framework=body.previous_year_framework if "previous_year_framework" in fields else None,
    )

  # Framework only: one räkenskapsår under BFNAR 2012:4.
  if wants_framework and not wants_entity_type:
    fiscal_year = await change_accounting_framework(ctx.session, ctx.company_id, ctx.user.id, framework_input())
    return JSONResponse({"data": {**(await _company_row(ctx) or {}), "fiscal_year": fiscal_year.to_json()}})

  if wants_entity_type:
    assert body.entity_type is not None
    # A correction may only land on a form a new company could be created as.
    if not is_entity_type_creatable(body.entity_type):
      return JSONResponse({"error": ENTITY_TYPE_CHANGE_ERRORS["ENTITY_TYPE_CHANGE_UNSUPPORTED"][1], "code": "ENTITY_TYPE_CHANGE_UNSUPPORTED"}, status_code=400)
    try:
      async with ctx.session.begin_nested():
        result = await entity_type_change.correct_company_entity_type(
          ctx.session, ctx.user.id, ctx.company_id, body.entity_type, body.accounting_framework if wants_framework else None
        )
    except Exception as e:
      ctx.log.error("correct_company_entity_type failed", error=repr(e))
      return JSONResponse({"error": "Företagsformen kunde inte ändras"}, status_code=500)
    if not result.get("ok"):
      code = result.get("code")
      status, message = ENTITY_TYPE_CHANGE_ERRORS.get(code or "", (400, "Företagsformen kunde inte ändras"))
      return JSONResponse({"error": message, **({"code": code} if code is not None else {})}, status_code=status)
    # A changed form moves the open years with it (the trigger on companies.entity_type). With the form unchanged the
    # correction only wrote the company default, so the framework is applied to the year as above.
    if wants_framework and result.get("changed") is False:
      await change_accounting_framework(ctx.session, ctx.company_id, ctx.user.id, framework_input())

  # Surface the row as it stands so the client can refresh its local state.
  return JSONResponse({"data": await _company_row(ctx)})


# ── POST /company/{id}/delete ────────────────────────────────────────────────────────────────────────────────


class DeleteCompanySchema(ZodModel):
  confirm_name: Annotated[ZString, min_len(1)]


# Store connections revoked when the company is archived: each table, its credential columns nulled. The
# store-uniqueness indexes allow a store to be connected to at most one company, and an archived company is hidden
# from its members, so an 'active' row left behind would block reconnecting the store from any new company.
STORE_CONNECTION_REVOKES: tuple[tuple[str, tuple[str, ...]], ...] = (
  ("woocommerce_connections", ("consumer_key_encrypted", "consumer_secret_encrypted", "oauth_state")),
  ("shopify_connections", ("client_id_encrypted", "client_secret_encrypted")),
  ("zettle_connections", ("refresh_token_encrypted", "oauth_state")),
  ("stripe_connections", ("oauth_state",)),
)


async def revoke_store_connections(session: DBSession, table: str, nulled: tuple[str, ...], company_id: UUID, archived_at: datetime) -> list[str]:
  """Flip the company's non-revoked connections in `table` to revoked (secrets nulled); the revoked row ids."""
  sets = ", ".join(["status = 'revoked'", "disconnected_at = :at", *(f"{column} = NULL" for column in nulled)])
  async with session.begin_nested():
    rows = (
      await session.execute(text(f"UPDATE {table} SET {sets} WHERE company_id = :c AND status <> 'revoked' RETURNING id"), {"at": archived_at, "c": company_id})
    ).all()
  return [str(r.id) for r in rows]


async def _insert_audit(session: DBSession, values: dict[str, Any]) -> None:
  async with session.begin_nested():
    await session.execute(
      text("""
        INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description)
        VALUES (:user_id, :company_id, :action, :table_name, :record_id, :actor_id, CAST(:old_state AS jsonb), CAST(:new_state AS jsonb), :description)
      """),
      {
        **values,
        "old_state": json.dumps(values.get("old_state")) if values.get("old_state") is not None else None,
        "new_state": json.dumps(values["new_state"]),
      },
    )


@router.post("/company/{id}/delete", summary="Archive a company (owner only)", response_model=None)
async def delete_company(request: Request, route_session: DBSession, route_user: RouteUser, id: str) -> Response:
  company_id_text = id
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  session = route_session

  try:
    body = await validate_body(request, DeleteCompanySchema)
  except ValidationFailed as failed:
    return failed.response

  # 1. The company must exist and be active (read regardless of membership; membership is enforced below).
  try:
    async with session.begin_nested():
      company = (await session.execute(text("SELECT id, name, archived_at FROM companies WHERE id = CAST(:c AS uuid)"), {"c": company_id_text})).one_or_none()
  except SQLAlchemyError as e:
    log.error("Failed to fetch company", {"companyId": company_id_text, "error": str(e)})
    return JSONResponse({"error": "Kunde inte hämta företag."}, status_code=500)
  if company is None or company.archived_at is not None:
    return JSONResponse({"error": "Företaget hittades inte."}, status_code=404)
  company_id: UUID = company.id

  # 2. The caller must be an owner of this company.
  try:
    async with session.begin_nested():
      role = (
        await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user.id})
      ).scalar_one_or_none()
  except SQLAlchemyError as e:
    log.error("Failed to fetch membership", {"companyId": company_id_text, "error": str(e)})
    return JSONResponse({"error": "Kunde inte verifiera behörighet."}, status_code=500)
  if role is None:
    return JSONResponse({"error": "Företaget hittades inte."}, status_code=404)
  if role != "owner":
    return JSONResponse({"error": "Endast ägaren kan radera ett företag."}, status_code=403)

  # 3. Only the name the UI displays is accepted: company_settings.company_name, else companies.name.
  # A failed lookup falls back to companies.name, as Accounted ignored the error.
  settings_name = None
  try:
    async with session.begin_nested():
      settings_name = (await session.execute(text("SELECT company_name FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one_or_none()
  except SQLAlchemyError:
    settings_name = None
  display_name = (settings_name or company.name).strip()
  if body.confirm_name.strip() != display_name:
    return JSONResponse({"error": "Företagsnamnet stämmer inte överens."}, status_code=400)

  # 3b. End the company's Stripe subscription (crm#1373): once the company is hidden nobody can open its billing page,
  # yet the subscription went on charging every period. Ended before the archive and fail closed: a company that
  # would keep being charged is not hidden. A failure after this point leaves the company visible and unsubscribed,
  # which a retry of the delete completes.
  try:
    async with session.begin_nested():
      stripe_ref = await billing.read_company_stripe_ref(session, company_id)
    if stripe_ref is not None:
      ended = await billing.end_company_subscriptions(billing.get_stripe(), company_id, stripe_ref)
      if ended:
        log.info("Ended the company subscription before archive", {"companyId": company_id_text, "subscriptionIds": ended})
  except Exception as err:
    log.error("Failed to end the company subscription before archive", {"companyId": company_id_text, "err": repr(err)})
    return JSONResponse({"error": "Kunde inte avsluta företagets abonnemang. Försök igen om en stund."}, status_code=502)

  # 4. Soft delete.
  archived = datetime.now(UTC)
  archived_at = _js_iso(archived)
  try:
    async with session.begin_nested():
      await session.execute(text("UPDATE companies SET archived_at = :at, archived_by = :u WHERE id = :c"), {"at": archived, "u": user.id, "c": company_id})
  except SQLAlchemyError as e:
    log.error("Failed to archive company", {"companyId": company_id_text, "error": str(e)})
    return JSONResponse({"error": "Kunde inte radera företaget."}, status_code=500)

  # 5. Clear the active-company preference if it pointed here.
  # Accounted ignored a failure here: the archive stands.
  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE user_preferences SET active_company_id = NULL WHERE user_id = :u AND active_company_id = :c"), {"u": user.id, "c": company_id}
      )
  except SQLAlchemyError:
    pass

  # 6. Revoke the company's store connections. Non-fatal, but never silent; each revoke is audited.
  for table, nulled in STORE_CONNECTION_REVOKES:
    try:
      revoked = await revoke_store_connections(session, table, nulled, company_id, archived)
    except Exception as e:
      log.error("Failed to revoke store connections on company archive", {"companyId": company_id_text, "table": table, "error": str(e)})
      continue
    for row_id in revoked:
      try:
        await _insert_audit(
          session,
          {
            "user_id": user.id,
            "company_id": company_id,
            "action": "UPDATE",
            "table_name": table,
            "record_id": row_id,
            "actor_id": user.id,
            "new_state": {"status": "revoked", "disconnected_at": archived_at},
            "description": f"Store connection revoked on company archive: {company.name}",
          },
        )
      except Exception as e:
        log.error("Failed to write audit_log row for connection revocation", {"companyId": company_id_text, "table": table, "error": str(e)})

  # 6b. End the company's mailbox grants through the mail seam; best effort, the archive stands.
  try:
    await mail_service.end_company_grants(company_id, user.id)
  except Exception as err:
    log.error("Failed to end mailbox grants on company archive", {"companyId": company_id_text, "err": repr(err)})

  # 7. Audit the archive (companies has no audit trigger). Never fails the request, never silent.
  try:
    await _insert_audit(
      session,
      {
        "user_id": user.id,
        "company_id": company_id,
        "action": "DELETE",
        "table_name": "companies",
        "record_id": company_id,
        "actor_id": user.id,
        "old_state": {"archived_at": None},
        "new_state": {"archived_at": archived_at, "archived_by": str(user.id)},
        "description": f"Company archived: {company.name}",
      },
    )
  except Exception as e:
    log.error("Failed to write audit_log row for company archive", {"companyId": company_id_text, "error": str(e)})

  # 8. Emit the event.
  await events.event_bus.emit(event(CompanyDeleted(company_id=company_id_text, user_id=str(user.id), archived_at=archived_at)), session=session)

  # 9. Where the user lands now: the same resolver as every request (the preference, then the first non-archived
  # membership), which skips the company just archived. A failed read leaves the field out: unknown is not "no
  # companies left", which the client turns into the delete-account action (crm#1042).
  data: dict[str, Any] = {"companyId": company_id_text, "archivedAt": archived_at}
  try:
    async with session.begin_nested():
      next_company_id = await get_active_company_id(session, user.id)
    data["nextCompanyId"] = str(next_company_id) if next_company_id else None
  except Exception as err:
    log.error("Failed to resolve the next active company after archive", {"companyId": company_id_text, "err": repr(err)})

  # 10. Clear the legacy company cookie if it named this company.
  response = JSONResponse({"data": data})
  match = re.search(f"{COMPANY_COOKIE}=([^;]+)", request.headers.get("cookie") or "")
  if match and match.group(1) == company_id_text:
    response.set_cookie(COMPANY_COOKIE, "", **_http_only_cookie_options(0))
  return response


# ── /company/{id}/migration-reset ────────────────────────────────────────────────────────────────────────────

EXPECTED_RESET_CODES = frozenset(
  {
    "COMPANY_RESET_NOT_FOUND",
    "COMPANY_RESET_FORBIDDEN",
    "COMPANY_RESET_INELIGIBLE",
    "COMPANY_RESET_CONFIRMATION_MISMATCH",
    "COMPANY_RESET_REASON_INVALID",
    "COMPANY_RESET_CONFIRMATION_REQUIRED",
  }
)


def _rpc_failure(result: dict[str, Any], ctx: RouteContext) -> JSONResponse:
  code = result.get("code")
  return error_response_from_code(
    code if code in EXPECTED_RESET_CODES else "COMPANY_RESET_FAILED", ctx.log, request_id=ctx.request_id, details=result.get("details")
  )


@router.get("/company/{id}/migration-reset", summary="Migration reset eligibility", response_model=None)
@with_route_context("company.migration-reset.preview")
async def migration_reset_preview(ctx: RouteContext, id: str) -> Response:
  if id != str(ctx.company_id):
    return private_no_store(error_response_from_code("COMPANY_RESET_NOT_FOUND", ctx.log, request_id=ctx.request_id))
  try:
    result = await migration_service.get_company_migration_reset_eligibility(ctx.session, ctx.company_id)
  except Exception as e:
    ctx.log.error("migration reset eligibility RPC failed", error=repr(e))
    return private_no_store(error_response_from_code("COMPANY_RESET_FAILED", ctx.log, request_id=ctx.request_id))
  if not (result or {}).get("ok"):
    return private_no_store(_rpc_failure(result or {"ok": False}, ctx))
  return private_no_store(JSONResponse(jsonable_encoder({"data": result.get("eligibility")})))


@router.post("/company/{id}/migration-reset", summary="Reset a migrated company", response_model=None)
@with_route_context("company.migration-reset.execute", require_write=True)
async def migration_reset_execute(request: Request, ctx: RouteContext, id: str) -> Response:
  if id != str(ctx.company_id):
    return private_no_store(error_response_from_code("COMPANY_RESET_NOT_FOUND", ctx.log, request_id=ctx.request_id))
  try:
    body = await validate_body(request, CompanyMigrationResetSchema, log=ctx.log, operation="company.migration-reset.execute")
  except ValidationFailed as failed:
    return private_no_store(failed.response)
  try:
    result = await migration_service.reset_company_for_migration(
      ctx.session,
      ctx.company_id,
      confirmed_name=body.confirm_name,
      reason=body.reason,
      confirm_no_filed_declarations=body.confirm_no_filed_declarations,
      confirm_retained_archive=body.confirm_retained_archive,
    )
  except Exception as e:
    ctx.log.error("migration reset RPC failed", error=repr(e))
    return private_no_store(error_response_from_code("COMPANY_RESET_FAILED", ctx.log, request_id=ctx.request_id))
  if not (result or {}).get("ok"):
    return private_no_store(_rpc_failure(result or {"ok": False}, ctx))
  replacement = result.get("replacement_company_id")
  if not replacement:
    ctx.log.error("migration reset RPC returned no replacement company id")
    return private_no_store(error_response_from_code("COMPANY_RESET_FAILED", ctx.log, request_id=ctx.request_id))
  response = JSONResponse(
    jsonable_encoder(
      {
        "data": {
          "resetId": result.get("reset_id"),
          "sourceCompanyId": result.get("source_company_id"),
          "replacementCompanyId": replacement,
          "archivedAt": result.get("archived_at"),
          "retainedCounts": result.get("counts"),
        }
      }
    )
  )
  response.set_cookie(COMPANY_COOKIE, str(replacement), **_http_only_cookie_options(60 * 60 * 24 * 365))
  return private_no_store(response)


@router.get("/company/{id}/migration-reset/archive", summary="Archive of the retained migration source", response_model=None)
@with_route_context("company.migration-reset.archive")
async def migration_reset_archive(request: Request, ctx: RouteContext, id: str) -> Response:
  session = ctx.session
  if id != str(ctx.company_id):
    return private_no_store(error_response_from_code("COMPANY_RESET_NOT_FOUND", ctx.log, request_id=ctx.request_id))

  async def owner_role() -> str | None:
    return (
      await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": ctx.company_id, "u": ctx.user.id})
    ).scalar_one_or_none()

  async def reset_link() -> Any:
    return (
      await session.execute(text("SELECT source_company_id, created_at FROM company_migration_resets WHERE replacement_company_id = :c"), {"c": ctx.company_id})
    ).one_or_none()

  try:
    async with session.begin_nested():
      role = await owner_role()
  except SQLAlchemyError as e:
    ctx.log.error("failed to authorize migration reset archive", error=repr(e))
    return private_no_store(error_response_from_code("INTERNAL_ERROR", ctx.log, request_id=ctx.request_id))
  if role != "owner":
    return private_no_store(error_response_from_code("COMPANY_RESET_FORBIDDEN", ctx.log, request_id=ctx.request_id))

  try:
    async with session.begin_nested():
      visible = await reset_link()
  except SQLAlchemyError as e:
    ctx.log.error("failed to find migration reset archive", error=repr(e))
    return private_no_store(error_response_from_code("INTERNAL_ERROR", ctx.log, request_id=ctx.request_id))
  if visible is None:
    return private_no_store(error_response_from_code("COMPANY_RESET_NOT_FOUND", ctx.log, request_id=ctx.request_id))

  # Authorization is repeated before the statutory export reads the archived source: the immutable reset row must
  # still link this active replacement to an archived source, and the caller must own the replacement now.
  try:
    async with session.begin_nested():
      reset = await reset_link()
  except SQLAlchemyError as e:
    ctx.log.error("failed to verify migration reset archive link", error=repr(e))
    return private_no_store(error_response_from_code("INTERNAL_ERROR", ctx.log, request_id=ctx.request_id))
  if reset is None or reset.source_company_id != visible.source_company_id:
    ctx.log.warning("migration reset archive link verification denied", userId=str(ctx.user.id), companyId=str(ctx.company_id))
    return private_no_store(error_response_from_code("COMPANY_RESET_FORBIDDEN", ctx.log, request_id=ctx.request_id))

  try:
    async with session.begin_nested():
      replacement_role = await owner_role()
      source_archived_at = (await session.execute(text("SELECT archived_at FROM companies WHERE id = :s"), {"s": reset.source_company_id})).scalar_one_or_none()
  except SQLAlchemyError as e:
    ctx.log.error("failed to verify retained migration source", error=repr(e))
    return private_no_store(error_response_from_code("INTERNAL_ERROR", ctx.log, request_id=ctx.request_id))
  if replacement_role != "owner" or source_archived_at is None:
    ctx.log.warning(
      "retained migration source access denied", userId=str(ctx.user.id), companyId=str(ctx.company_id), sourceCompanyId=str(reset.source_company_id)
    )
    return private_no_store(error_response_from_code("COMPANY_RESET_FORBIDDEN", ctx.log, request_id=ctx.request_id))

  estimate_only = request.query_params.get("estimate") == "1"
  include_documents = request.query_params.get("include_documents") != "false"
  source_id: UUID = reset.source_company_id

  if estimate_only:
    try:
      estimate = await full_archive_export.estimate_archive_size(session, source_id, "all")
    except Exception as e:
      ctx.log.error(
        "migration reset source archive estimate failed", error=repr(e), userId=str(ctx.user.id), companyId=str(ctx.company_id), sourceCompanyId=str(source_id)
      )
      return private_no_store(error_response_from_code("COMPANY_RESET_FAILED", ctx.log, request_id=ctx.request_id))
    return private_no_store(
      JSONResponse(
        {
          "data": {
            "total_bytes": estimate.total_bytes,
            "document_bytes": estimate.document_bytes,
            "document_count": estimate.document_count,
            "archived_at": reset.created_at.isoformat(),
          }
        }
      )
    )

  filename = f"migration_reset_archive_{today_iso_stockholm().replace('-', '')}.zip"
  log_context = {
    "userId": str(ctx.user.id),
    "companyId": str(ctx.company_id),
    "sourceCompanyId": str(source_id),
    "includeDocuments": include_documents,
    "filename": filename,
  }
  # Streamed as it is written (as /reports/full-archive): a failure after the headers can only cut the download off,
  # so it is logged here.
  archive = full_archive_export.stream_full_archive(source_id, scope="all", include_documents=include_documents)
  return file_response(
    streamed_body(
      archive,
      StreamedBodyHooks(
        on_end=lambda size: ctx.log.info("migration reset source archive generated", **log_context, sizeBytes=size),
        on_error=lambda error, sent: ctx.log.error("migration reset source archive generation failed", **log_context, error=repr(error), bytesSent=sent),
        on_cancel=lambda sent: ctx.log.info("migration reset source archive download cancelled", **log_context, bytesSent=sent),
      ),
    ),
    filename=filename,
    content_type="application/zip",
    cache_control="private, no-store",
  )
