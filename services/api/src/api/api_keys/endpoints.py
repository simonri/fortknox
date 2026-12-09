"""The API-key settings routes (ports of src/app/api/settings/api-keys/route.ts and [id]/route.ts).

GET lists the active company's keys (never the key value) with their allowlists and the caller's companies for the
picker, plus the caller's own keys homed elsewhere that reach it (`scope=mine`: the caller's own keys in every company
they belong to); POST mints a key and returns it once; DELETE revokes; PATCH sets the unattended commit limit and/or
the company allowlist with its read-only levels (the latter only by the key's owner). DELETE and PATCH address a key
homed in the active company or the caller's own wherever it is homed, and anchor every write on the key's own
company. Bodies, statuses and error codes are Accounted's.

Accounted ran these reads and writes on the session client, under the api_keys policies: a key is visible to its
owner and to its company's owners and admins (api_keys_select), and only an owner or admin of its company may update
or revoke it (api_keys_update). Fortknox has no RLS, so the predicates are written into the queries: an invisible key
reads as absent (404, or success for a revoke), and a revoke or limit the update policy refuses matches no row (403
key_company_admin_required for the revoke, 404 for the limit, as the TS answered).
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.responses import Response

from api.api_keys import service
from api.api_keys.schemas import ZOD_UUID_RE, ApiKeyPatchBody
from api.api_keys.service import DEFAULT_SCOPES, OAUTH_MCP_KEY_NAME, ApiKeyRpcError, find_stage_approve_conflict, generate_api_key, validate_scopes
from api.auth.oauth_partner_clients import partner_client_names, partner_slug_of
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.invariants.uuid import is_uuid
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import ZodModel
from api.companies import service as companies_service
from api.companies.permissions import user_is_company_admin

router = APIRouter(tags=["api-keys"])


MAX_LIVE_KEYS = 10

# Amounts are Decimal inside; PostgREST and the TS route answered numeric as a JSON number at the boundary.
_JSON_NUMBERS: dict[Any, Any] = {Decimal: lambda d: int(d) if d == d.to_integral_value() else float(d)}


def js_name_slice(value: str, end: int) -> str:
  """name.slice(0, end): JS slices UTF-16 code units, so an emoji (two units) counts twice. A cut through a surrogate
  pair would leave a lone high surrogate, which Postgres text (UTF-8) cannot hold and the TS insert failed on; the
  dangling half is dropped instead (DECISIONS 2026-11-16)."""
  sliced = value.encode("utf-16-le", "surrogatepass")[: end * 2].decode("utf-16-le", "surrogatepass")
  if sliced and "\ud800" <= sliced[-1] <= "\udbff":
    sliced = sliced[:-1]
  return sliced


def _uuid_list(value: object, *, min_items: int, max_items: int) -> list[str] | None:
  """z.array(z.string().uuid()).min(n).max(m): the list, or None when invalid."""
  if not isinstance(value, list) or not (min_items <= len(value) <= max_items):
    return None
  if not all(isinstance(v, str) and ZOD_UUID_RE.match(v) for v in value):
    return None
  return list(value)


def _picker_ids(memberships: list[Any]) -> list[str]:
  return [str(company.company_id) for company in memberships]


class ListQuery(ZodModel):
  """`scope=mine`: the caller's own keys in every company they belong to, the list the byrå cockpit shows. Omitted:
  the active company's keys."""

  scope: Literal["mine"] | None = None


def _newest_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """String(b.created_at).localeCompare(String(a.created_at)): newest first by the timestamp's text, which for one
  time zone orders as time does."""
  return sorted(rows, key=lambda r: r["created_at"], reverse=True)


@router.get("/settings/api-keys", summary="List the company's API keys", response_model=None)
@with_route_context("api_key.list")
async def list_api_keys(request: Request, ctx: RouteContext) -> Response:
  """The keys homed in the active company (a member sees their own, an owner or admin every member's), plus the
  caller's own person keys homed in another company they belong to that reach the active one too. With `scope=mine`,
  the caller's own keys in every company they still belong to instead. Each row names its source, the partner behind
  a partner sign-in (`client_label`), a colleague's key's owner (`owner_name`) and its service account."""
  session, log, request_id = ctx.session, ctx.log, ctx.request_id
  try:
    query = validate_query(request.query_params, ListQuery, log=log, operation="api_key.list")
  except ValidationFailed as failed:
    return failed.response
  mine = query.scope == "mine"
  active = str(ctx.company_id)

  try:
    own = await service.list_own_keys(session, ctx.user.id)
    if mine:
      rows = own
    else:
      is_admin = await user_is_company_admin(session, ctx.company_id, ctx.user.id)
      rows = await service.list_company_keys(session, ctx.company_id, only_user_id=None if is_admin else ctx.user.id)
  except Exception as e:
    log.exception("api_keys list failed", error=repr(e))
    return error_response(e, log, request_id=request_id)

  # The caller's own person keys homed in another company: candidates for the active company's list when they reach
  # it. A service-account key reaches only its account's company, so it never follows its sponsor here.
  own_elsewhere: list[dict[str, Any]] = []
  if not mine:
    listed = {r["id"] for r in rows}
    own_elsewhere = [k for k in own if str(k["company_id"]) != active and not k["service_account_id"] and k["id"] not in listed]

  try:
    companies = await companies_service.list_user_companies_for_picker(session, ctx.user.id, active_company_id=ctx.company_id)
  except Exception as e:
    log.exception("company picker list failed", error=repr(e))
    return error_response(e, log, request_id=request_id)

  # A key homed in a company the caller has since left is not theirs to manage any more.
  member_ids = set(_picker_ids(companies))
  homed = [r for r in rows if not mine or str(r["company_id"]) in member_ids]
  elsewhere = [k for k in own_elsewhere if str(k["company_id"]) in member_ids]
  candidates = [*homed, *elsewhere]

  allowlists: dict[str, list[str]] = {}
  read_only: dict[str, list[str]] = {}
  if candidates:
    links = (
      await session.execute(
        text("SELECT api_key_id, company_id, access FROM api_key_companies WHERE api_key_id = ANY(:ids) ORDER BY created_at, company_id"),
        {"ids": [r["id"] for r in candidates]},
      )
    ).all()
    for link in links:
      allowlists.setdefault(str(link.api_key_id), []).append(str(link.company_id))
      if link.access == "read":
        read_only.setdefault(str(link.api_key_id), []).append(str(link.company_id))

  # An own key homed elsewhere joins the list when it reaches the active company: unrestricted, or this company on its
  # allowlist. Newest first across both sources.
  reaching_here = [k for k in elsewhere if str(k["id"]) not in allowlists or active in allowlists[str(k["id"])]]
  keys = homed if not reaching_here else _newest_first([*homed, *reaching_here])

  # The account names of service-account keys, within the companies the listed keys are homed in.
  account_ids = list(dict.fromkeys(k["service_account_id"] for k in keys if k["service_account_id"]))
  account_names: dict[Any, str] = {}
  if account_ids:
    homes = list(dict.fromkeys(k["company_id"] for k in keys)) if mine else [ctx.company_id]
    try:
      accounts = (
        await session.execute(
          text("SELECT id, name FROM service_accounts WHERE company_id = ANY(:homes) AND id = ANY(:ids)"), {"homes": homes, "ids": account_ids}
        )
      ).all()
    except Exception as e:
      log.exception("service_accounts list failed", error=repr(e))
      return error_response(e, log, request_id=request_id)
    account_names = {a.id: a.name for a in accounts}

  # A colleague's key carries its owner's name (full name, else e-mail). The name only decorates the row, so a failed
  # read leaves it unnamed instead of failing the list.
  colleague_ids = list(dict.fromkeys(k["user_id"] for k in keys if k["user_id"] != ctx.user.id and not k["service_account_id"]))
  owner_names: dict[Any, str] = {}
  if colleague_ids:
    try:
      async with session.begin_nested():
        owners = (await session.execute(text("SELECT id, full_name, email FROM profiles WHERE id = ANY(:ids)"), {"ids": colleague_ids})).all()
    except Exception as e:
      log.warning("key owner names read failed", error=repr(e))
    else:
      for owner in owners:
        name = (owner.full_name or "").strip() or owner.email
        if name:
          owner_names[owner.id] = name

  # Keys minted through a partner row carry 'partner:<slug>'; the list names them by the partner.
  partner_slugs = [slug for slug in (partner_slug_of(k["client"]) for k in keys) if slug is not None]
  partner_names = await partner_client_names(session, partner_slugs) if partner_slugs else {}

  data = []
  for row in keys:
    key = {k: v for k, v in row.items() if k not in ("user_id", "service_account_id", "company_id")}
    key_id = str(row["id"])
    account_id = row["service_account_id"]
    is_own = row["user_id"] == ctx.user.id
    data.append(
      {
        **key,
        "client_label": partner_names.get(partner_slug_of(row["client"]) or ""),
        "is_own": is_own,
        "owner_name": None if is_own else owner_names.get(row["user_id"]),
        "service_account": {"id": account_id, "name": account_names[account_id]} if account_id and account_id in account_names else None,
        "source": "signin" if row["name"] == OAUTH_MCP_KEY_NAME else "manual",
        "company_ids": allowlists.get(key_id),
        "read_only_company_ids": read_only.get(key_id),
      }
    )
  meta = {
    "companies": [{"company_id": c.company_id, "name": c.name, "is_active": c.company_id == active} for c in companies],
  }
  return JSONResponse(jsonable_encoder({"data": data, "meta": meta}, custom_encoder=_JSON_NUMBERS))


@router.post("/settings/api-keys", summary="Create an API key", response_model=None)
@with_route_context("api_key.create", require_write=True)
async def create_api_key(request: Request, ctx: RouteContext) -> Response:
  session, log, request_id = ctx.session, ctx.log, ctx.request_id
  company_id = str(ctx.company_id)

  name = "Unnamed key"
  scopes: list[str] = list(DEFAULT_SCOPES)
  acknowledge_sod = False
  mode = "live"
  requested_company_ids: list[str] | None = None
  requested_read_only: list[str] | None = None
  try:
    body = json_parse(await request.body())
  except (ValueError, RecursionError):
    body = None  # Empty body: use defaults.
  if isinstance(body, dict):
    if body.get("name") and isinstance(body["name"], str):
      name = js_name_slice(body["name"], 100)
    acknowledge_sod = body.get("acknowledge_sod") is True
    if body.get("mode") == "test":
      mode = "test"
    parsed = validate_scopes(body.get("scopes"))
    if parsed:
      scopes = parsed
    elif "scopes" in body:
      return error_response_from_code("API_KEY_SCOPE_INVALID", log, request_id=request_id, details={"received": body.get("scopes")})
    if body.get("company_ids") is not None:
      ids = _uuid_list(body["company_ids"], min_items=1, max_items=200)
      if ids is None:
        return error_response_from_code(
          "VALIDATION_ERROR", log, request_id=request_id, details={"field": "company_ids", "reason": "invalid", "received": body["company_ids"]}
        )
      requested_company_ids = ids
    if body.get("read_only_company_ids") is not None:
      ids = _uuid_list(body["read_only_company_ids"], min_items=0, max_items=200)
      if ids is None:
        return error_response_from_code(
          "VALIDATION_ERROR",
          log,
          request_id=request_id,
          details={"field": "read_only_company_ids", "reason": "invalid", "received": body["read_only_company_ids"]},
        )
      requested_read_only = ids

  # The OAuth marker name is reserved: a hand-minted key must not tick the "connected to Claude" step.
  if name.strip() == OAUTH_MCP_KEY_NAME:
    return error_response_from_code(
      "VALIDATION_ERROR", log, request_id=request_id, details={"field": "name", "reason": "reserved", "reserved": OAUTH_MCP_KEY_NAME}
    )

  try:
    memberships = await companies_service.list_user_companies_for_picker(session, ctx.user.id, active_company_id=ctx.company_id)
  except Exception as e:
    log.exception("company picker list failed", error=repr(e))
    return error_response(e, log, request_id=request_id)

  key_company_id = company_id
  allowlist: list[str] | None = None
  read_only: list[str] | None = None
  has_read_only = bool(requested_read_only)
  if requested_company_ids or has_read_only:
    member_ids = set(_picker_ids(memberships))
    selection_ids = requested_company_ids if requested_company_ids is not None else _picker_ids(memberships)
    foreign = list(dict.fromkeys(i for i in [*selection_ids, *(requested_read_only or [])] if i not in member_ids))
    if foreign:
      return error_response_from_code(
        "FORBIDDEN", log, request_id=request_id, details={"field": "company_ids", "reason": "not_a_member", "company_ids": foreign}
      )
    selection_set = set(selection_ids)
    not_selected = [i for i in requested_read_only or [] if i not in selection_set]
    if not_selected:
      return error_response_from_code(
        "VALIDATION_ERROR", log, request_id=request_id, details={"field": "read_only_company_ids", "reason": "not_selected", "company_ids": not_selected}
      )
    selection = companies_service.resolve_company_selection(list(selection_ids), memberships, company_id, list(requested_read_only or []))
    if selection:
      key_company_id = selection.default_company_id
      allowlist = selection.company_ids
      read_only = selection.read_only_company_ids

  # Only an owner or admin of the key's company may mint a key for it.
  key_membership = next((c for c in memberships if str(c.company_id) == key_company_id), None)
  if key_membership is None or key_membership.role not in ("owner", "admin"):
    return error_response_from_code(
      "FORBIDDEN", log, request_id=request_id, details={"field": "company_id", "reason": "admin_required", "company_id": key_company_id}
    )

  # Segregation of duties: a key that both stages and approves needs an explicit acknowledgement.
  conflicting_scope = find_stage_approve_conflict(scopes)
  if conflicting_scope and not acknowledge_sod:
    return error_response_from_code(
      "API_KEY_SOD_CONFLICT", log, request_id=request_id, details={"conflicting_scope": conflicting_scope, "approve_scope": "pending_operations:approve"}
    )
  sod_acknowledged_at = datetime.now(UTC) if conflicting_scope else None

  count = (await session.execute(text("SELECT count(*) FROM api_keys WHERE company_id = :c AND revoked_at IS NULL"), {"c": ctx.company_id})).scalar_one()
  if count >= MAX_LIVE_KEYS:
    return error_response_from_code("API_KEY_QUOTA_EXCEEDED", log, request_id=request_id, details={"activeCount": count, "limit": MAX_LIVE_KEYS})

  key, key_hash, prefix = generate_api_key(mode)  # type: ignore[arg-type]

  try:
    created_key_id = await service.create_api_key_with_allowlist(
      session,
      user_id=ctx.user.id,
      company_id=UUID(key_company_id),
      key_hash=key_hash,
      key_prefix=prefix,
      name=name,
      scopes=scopes,
      mode=mode,
      client=None,
      refresh_token_hash=None,
      sod_acknowledged_at=sod_acknowledged_at,
      sod_acknowledged_by=ctx.user.id if sod_acknowledged_at else None,
      unattended_commit_limit=None,
      company_ids=[UUID(i) for i in allowlist] if allowlist is not None else None,
      read_only_company_ids=[UUID(i) for i in read_only] if read_only is not None else None,
    )
  except Exception as e:
    log.exception("api_key create failed", error=repr(e))
    return error_response_from_code("API_KEY_CREATE_FAILED", log, request_id=request_id, details={"reason": get_error_message(e)})
  if created_key_id is None:
    log.error("api_key create failed", error="create_api_key_with_allowlist returned no id")
    return error_response_from_code("API_KEY_CREATE_FAILED", log, request_id=request_id, details={"reason": "no id"})

  stored: dict[str, Any] | None
  try:
    stored = await service.read_created_key(session, created_key_id, ctx.user.id)
  except Exception as e:
    log.exception("api_key read-back after create failed", error=repr(e))
    stored = None
  if stored is None:
    log.error("api_key read-back after create failed", error="no row")
  data = stored or {"id": created_key_id, "key_prefix": prefix, "name": name, "scopes": scopes, "mode": mode, "created_at": None}

  if sod_acknowledged_at:
    # High-risk security event: the creator self-attested the stage+approve combination.
    log.warning(
      "api_key.sod_acknowledged",
      keyId=str(data["id"]),
      keyPrefix=data["key_prefix"],
      conflictingScope=conflicting_scope,
      scopes=scopes,
      acknowledgedBy=str(ctx.user.id),
      companyId=key_company_id,
    )

  return JSONResponse(jsonable_encoder({"data": {**data, "company_ids": allowlist, "read_only_company_ids": read_only, "key": key}}))


@dataclass(frozen=True, slots=True)
class ManageableKey:
  id: str
  user_id: UUID
  company_id: str


# api_keys_update: an owner or admin of the key's own company (user_is_company_admin(company_id)).
_KEY_COMPANY_ADMIN = (
  "EXISTS (SELECT 1 FROM company_members cm WHERE cm.company_id = api_keys.company_id AND cm.user_id = :me AND cm.role IN ('owner', 'admin'))"
)


async def _find_manageable_key(ctx: RouteContext, key_id: str) -> ManageableKey | None:
  """The live key `key_id` when this caller may address it here: one homed in the active company (where an admin also
  manages colleagues' keys), or the caller's own wherever it is homed (the byrå cockpit). The read applies
  api_keys_select (the owner, or an owner or admin of the key's company); every write after it is filtered on the key's
  own company and applies api_keys_update."""
  row = (
    await ctx.session.execute(
      text(f"""
        SELECT id, user_id, company_id FROM api_keys
         WHERE id = CAST(:k AS uuid) AND revoked_at IS NULL AND (user_id = :me OR {_KEY_COMPANY_ADMIN})
      """),
      {"k": key_id, "me": ctx.user.id},
    )
  ).first()
  if row is None:
    return None
  if str(row.company_id) != str(ctx.company_id) and row.user_id != ctx.user.id:
    return None
  return ManageableKey(id=str(row.id), user_id=row.user_id, company_id=str(row.company_id))


def _malformed_key_id(key_id: str, ctx: RouteContext) -> Response | None:
  """withRouteContext's uuidParams { id: 'NOT_FOUND' }: a path id that is not a uuid names no row."""
  if is_uuid(key_id):
    return None
  return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, reason="path parameter id is not a uuid")


@router.delete("/settings/api-keys/{key_id}", summary="Revoke an API key", response_model=None)
@with_route_context("api_key.revoke", require_write=True)
async def revoke_api_key(request: Request, ctx: RouteContext, key_id: str) -> Response:
  if (malformed := _malformed_key_id(key_id, ctx)) is not None:
    return malformed
  try:
    key = await _find_manageable_key(ctx, key_id)
  except Exception as e:
    return JSONResponse({"error": get_error_message(e)}, status_code=500)
  # Nothing this caller may revoke under that id: the answer a revoke of a missing or already revoked key always gave.
  if key is None:
    return JSONResponse({"success": True})

  try:
    async with ctx.session.begin_nested():
      revoked = (
        await ctx.session.execute(
          text(f"""
            UPDATE api_keys SET revoked_at = now()
             WHERE id = CAST(:k AS uuid) AND company_id = CAST(:c AS uuid) AND revoked_at IS NULL AND {_KEY_COMPANY_ADMIN}
            RETURNING id
          """),
          {"k": key_id, "c": key.company_id, "me": ctx.user.id},
        )
      ).first()
  except Exception as e:
    return JSONResponse({"error": get_error_message(e)}, status_code=500)
  # api_keys_update takes an owner or admin role in the key's own company and refuses by changing no row: the key is
  # still live, so the answer must not say it is gone.
  if revoked is None:
    return error_response_from_code(
      "FORBIDDEN", ctx.log, request_id=ctx.request_id, details={"reason": "key_company_admin_required", "company_id": key.company_id}
    )
  return JSONResponse({"success": True})


@router.patch("/settings/api-keys/{key_id}", summary="Update an API key's limit and companies", response_model=None)
@with_route_context("api_key.update", require_write=True)
async def update_api_key(request: Request, ctx: RouteContext, key_id: str) -> Response:
  session, log, request_id = ctx.session, ctx.log, ctx.request_id
  if (malformed := _malformed_key_id(key_id, ctx)) is not None:
    return malformed
  try:
    body = await validate_body(request, ApiKeyPatchBody, log=log, operation="api_key.update")
  except ValidationFailed as failed:
    return failed.response
  fields = body.model_fields_set
  limit = body.unattended_commit_limit if "unattended_commit_limit" in fields else ...
  requested_company_ids = body.company_ids if "company_ids" in fields else ...
  requested_read_only = body.read_only_company_ids if "read_only_company_ids" in fields else ...

  edits_companies = requested_company_ids is not ... or requested_read_only is not ...
  # The key must be one this caller may address here, and live.
  try:
    existing = await _find_manageable_key(ctx, key_id)
  except Exception as e:
    return JSONResponse({"error": get_error_message(e)}, status_code=500)
  if existing is None:
    return JSONResponse({"error": "API-nyckeln hittades inte."}, status_code=404)
  if edits_companies and existing.user_id != ctx.user.id:
    return error_response_from_code("FORBIDDEN", log, request_id=request_id, details={"field": "company_ids", "reason": "owner_required"})
  # The company the key is listed under and defaults to: the active company in the company view; the byrå cockpit
  # edits the caller's own keys wherever they are homed, so every check below anchors on the key.
  key_company_id = existing.company_id

  data: dict[str, Any] | None = None
  if limit is not ...:
    try:
      # Revoked keys are deliberately excluded. api_keys_update (owner or admin of the key's company) refuses by
      # matching no row.
      async with session.begin_nested():
        updated = (
          await session.execute(
            text(f"""
              UPDATE api_keys SET unattended_commit_limit = :l
               WHERE id = CAST(:k AS uuid) AND company_id = CAST(:c AS uuid) AND revoked_at IS NULL AND {_KEY_COMPANY_ADMIN}
              RETURNING id, unattended_commit_limit
            """),
            {"l": limit, "k": key_id, "c": key_company_id, "me": ctx.user.id},
          )
        ).first()
    except Exception as e:
      return JSONResponse({"error": get_error_message(e)}, status_code=500)
    if updated is None:
      return JSONResponse({"error": "API-nyckeln hittades inte."}, status_code=404)
    data = {"id": str(updated.id), "unattended_commit_limit": updated.unattended_commit_limit}

  allowlist: list[str] | None | Any = ...
  read_only: list[str] | None | Any = ...
  if edits_companies:
    try:
      memberships = await companies_service.list_user_companies_for_picker(session, ctx.user.id, active_company_id=UUID(key_company_id))
    except Exception as e:
      log.exception("company picker list failed", error=repr(e))
      return error_response(e, log, request_id=request_id)

    member_ids = set(_picker_ids(memberships))
    # A key homed in a company the caller has since left is not theirs to manage from here (the own list's rule).
    if key_company_id not in member_ids:
      return JSONResponse({"error": "API-nyckeln hittades inte."}, status_code=404)
    foreign_selection = [c for c in (requested_company_ids if isinstance(requested_company_ids, list) else []) if c not in member_ids]
    foreign_read_only = [c for c in (requested_read_only if isinstance(requested_read_only, list) else []) if c not in member_ids]
    foreign = list(dict.fromkeys([*foreign_selection, *foreign_read_only]))
    if foreign:
      return error_response_from_code(
        "FORBIDDEN",
        log,
        request_id=request_id,
        details={"field": "company_ids" if foreign_selection else "read_only_company_ids", "reason": "not_a_member", "company_ids": foreign},
      )
    if isinstance(requested_company_ids, list) and key_company_id not in requested_company_ids:
      return error_response_from_code(
        "VALIDATION_ERROR", log, request_id=request_id, details={"field": "company_ids", "reason": "key_company_required", "company_id": key_company_id}
      )

    rows: list[Any] = []
    if requested_company_ids is ... or requested_read_only is ...:
      try:
        rows = list(
          (
            await session.execute(text("SELECT company_id, access FROM api_key_companies WHERE api_key_id = :k ORDER BY created_at, company_id"), {"k": key_id})
          ).all()
        )
      except Exception as e:
        log.exception("api_key_companies read failed", error=repr(e))
        return error_response_from_code("INTERNAL_ERROR", log, request_id=request_id)

    all_member_ids = _picker_ids(memberships)
    if requested_company_ids is ...:
      next_selection = [str(r.company_id) for r in rows] if rows else all_member_ids
    else:
      next_selection = requested_company_ids if requested_company_ids is not None else all_member_ids
    selection_set = set(next_selection)
    if requested_read_only is ...:
      next_read_only = [str(r.company_id) for r in rows if r.access == "read" and str(r.company_id) in selection_set]
    else:
      next_read_only = requested_read_only or []
    not_selected = [c for c in next_read_only if c not in selection_set]
    if not_selected:
      return error_response_from_code(
        "VALIDATION_ERROR", log, request_id=request_id, details={"field": "read_only_company_ids", "reason": "not_selected", "company_ids": not_selected}
      )

    selection = companies_service.resolve_company_selection(list(next_selection), memberships, key_company_id, list(next_read_only))
    if not selection:
      return error_response_from_code("VALIDATION_ERROR", log, request_id=request_id, details={"field": "company_ids", "reason": "no_company"})
    allowlist = selection.company_ids
    read_only = selection.read_only_company_ids
    if allowlist and key_company_id not in allowlist:
      return error_response_from_code(
        "VALIDATION_ERROR", log, request_id=request_id, details={"field": "company_ids", "reason": "key_company_required", "company_id": key_company_id}
      )

    try:
      await service.replace_api_key_allowlist(
        session,
        api_key_id=UUID(key_id),
        company_ids=[UUID(c) for c in allowlist] if allowlist is not None else None,
        read_only_company_ids=[UUID(c) for c in read_only or []],
      )
    except (ApiKeyRpcError, Exception) as e:
      log.exception("replace_api_key_allowlist failed", error=repr(e))
      return error_response_from_code("INTERNAL_ERROR", log, request_id=request_id)

  out: dict[str, Any] = {"id": key_id}
  if data is not None:
    out["unattended_commit_limit"] = data["unattended_commit_limit"]
  if allowlist is not ...:
    out["company_ids"] = allowlist
  if read_only is not ...:
    out["read_only_company_ids"] = read_only
  return JSONResponse(jsonable_encoder({"data": out}, custom_encoder=_JSON_NUMBERS))
