"""Fixed-asset register routes (ports of src/app/api/assets/route.ts, [id]/route.ts and [id]/dispose/route.ts,
assets.api.01):

  GET    /assets                 the register (`?active=true`: not disposed), each row annotated with
                                 has_posted_depreciation and deletable
  POST   /assets                 create an asset (K3 component and K2 Ej-K2 account gates first)
  GET    /assets/{id}            one asset, annotated as in the list
  PATCH  /assets/{id}            update an asset (the same gates, judged on the row as it will end up)
  DELETE /assets/{id}            remove a register row that never reached the books
  POST   /assets/{id}/dispose    sell, scrap or transfer an asset (one atomic disposal voucher)

The register's contracts, rules and service are the closing module's (api.closing.service: asset-api.ts,
asset-service.ts, k3-components.ts, k2-account-guard.ts); until closing lands its functions are stubs. The gates are
the route files' own inline code, not asset-api.ts' checkCreateAssetGates/checkUpdateAssetGates: their bodies differ
(no message_en on K3_REQUIRED_FOR_COMPONENTS, no details on K2_EXCLUDED_ACCOUNT). Accounted's ensureInitialized() has
no counterpart: event handlers register at import (PLAN 4.5).
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.assets import repository
from api.closing import service as closing
from api.common.errors import error_response
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.money import to_double

router = APIRouter(tags=["assets"])

_K3_REQUIRED_MESSAGE = "Komponentuppdelning (k3_components) kräver att företaget tillämpar K3 (BFNAR 2012:1)."


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(to_js_value(data), status_code=status_code)


def _asset_not_found() -> JSONResponse:
  return _json({"error": {"code": "ASSET_NOT_FOUND"}}, 404)


def _k3_required() -> JSONResponse:
  return _json({"error": {"code": "K3_REQUIRED_FOR_COMPONENTS", "message": _K3_REQUIRED_MESSAGE}}, 422)


def _k2_excluded(excluded: Any, entity_type: str | None) -> JSONResponse:
  messages = closing.k2_excluded_account_messages(excluded, entity_type)
  return _json({"error": {"code": "K2_EXCLUDED_ACCOUNT", "message": messages["message_sv"], "message_en": messages["message_en"]}}, 422)


async def _company_framework(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  """`.from('companies').select('accounting_framework, entity_type').eq('id', companyId).single()`'s data: the row,
  or None (the routes read no error, so a failed read is "not K3")."""
  # A savepoint, so a failed read leaves the request's transaction usable (supabase-js's reads were independent).
  try:
    async with session.begin_nested():
      row = (await session.execute(text("SELECT accounting_framework, entity_type FROM companies WHERE id = :id"), {"id": company_id})).mappings().first()
  except DBAPIError:
    return None
  return dict(row) if row is not None else None


def _coalesce(value: Any, fallback: Any) -> Any:
  """JS `value ?? fallback`."""
  return fallback if value is None else value


def _number(value: Any) -> float:
  """JS Number(value) of a numeric column (a Decimal, a numeric string or a number)."""
  return to_double(value) if isinstance(value, Decimal | str | int) and not isinstance(value, bool) else float(value)


def _framework(company: dict[str, Any] | None) -> str | None:
  return company.get("accounting_framework") if company else None


def _entity_type(company: dict[str, Any] | None) -> str | None:
  return company.get("entity_type") if company else None


def _annotated(asset: dict[str, Any], posted: bool) -> dict[str, Any]:
  return {**asset, "has_posted_depreciation": posted, "deletable": closing.asset_delete_block_reason(asset, posted) is None}


@router.get("/assets", summary="List the asset register", response_model=None)
@with_route_context("assets.list")
async def list_assets(request: Request, ctx: RouteContext) -> Response:
  values = request.query_params.getlist("active")
  active_only = bool(values) and values[0] == "true"
  try:
    data = await closing.list_assets(ctx.session, ctx.company_id, active_only=active_only)

    # Annotate each asset with whether any depreciation has been posted against it. The UI uses this to lock the
    # acquisition-basis fields (date/cost/category): once avskrivningar are booked a correction must go through
    # storno (the service enforces the same rule server-side).
    posted_ids: set[str] = set()
    if data:
      try:
        posted_ids = await repository.posted_depreciation_asset_ids(ctx.session, ctx.company_id, [a["id"] for a in data])
      except DBAPIError as e:
        raise RuntimeError(f"Failed to load depreciation status: {e}") from e

    # deletable: a row that never reached the books (no posted depreciation, not disposed) may be removed with
    # DELETE /assets/{id}; the UI shows "Ta bort" only then. Same rule the delete enforces server-side.
    return _json({"data": [_annotated(asset, str(asset["id"]) in posted_ids) for asset in data]})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.post("/assets", summary="Create an asset", response_model=None)
@with_route_context("assets.create", require_write=True)
async def create_asset(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, closing.CreateAssetSchema))
  except ValidationFailed as failed:
    return failed.response
  # Framework gates. One companies fetch serves both checks:
  # 1. K3_REQUIRED_FOR_COMPONENTS: K3 component depreciation is only meaningful when the company applies K3. Reject
  #    the write with 422 rather than silently dropping the field, so the user knows their input was discarded.
  # 2. K2_EXCLUDED_ACCOUNT: accounts flagged k2_excluded ("Ej K2") in the BAS reference may not carry assets under
  #    K2. Checked on the RESOLVED accounts, mirroring what createAsset() will persist: an explicit override, or the
  #    framework-aware category default (a non-K3 company's immaterial default is the acquired pair 1090/1099, which
  #    is lawful, so only a deliberate override can trip this). The guard supplies the message.
  company = await _company_framework(ctx.session, ctx.company_id)
  is_k3_company = _framework(company) == "k3"
  if body.get("k3_components") is not None and not is_k3_company:
    return _k3_required()
  if not is_k3_company:
    defaults = closing.default_accounts_for_category(body["category"], _framework(company))
    excluded = closing.find_k2_excluded_account(
      [_coalesce(body.get("bas_asset_account"), defaults["asset"]), _coalesce(body.get("bas_accumulated_account"), defaults["accumulated"])]
    )
    if excluded:
      return _k2_excluded(excluded, _entity_type(company))
  try:
    asset = await closing.create_asset(ctx.session, ctx.company_id, ctx.user.id, body)
    return _json({"data": asset})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.get("/assets/{asset_id}", summary="Get an asset", response_model=None)
@with_route_context("assets.get")
async def get_asset(ctx: RouteContext, asset_id: str) -> Response:
  try:
    asset = await closing.get_asset(ctx.session, ctx.company_id, asset_id)
    if not asset:
      return _asset_not_found()
    # Same annotation as the list: the UI locks the basis fields on has_posted_depreciation and offers "Ta bort"
    # only on deletable.
    posted = await closing.has_posted_depreciation(ctx.session, ctx.company_id, str(asset["id"]))
    return _json({"data": _annotated(asset, posted)})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.patch("/assets/{asset_id}", summary="Update an asset", response_model=None)
@with_route_context("assets.update", require_write=True)
async def update_asset(request: Request, ctx: RouteContext, asset_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, closing.UpdateAssetSchema))
  except ValidationFailed as failed:
    return failed.response

  # K3 component depreciation gating + cross-sum check. The schema cannot see the existing asset's
  # acquisition_cost, so both the framework check and the sum validation run here before update_asset().
  if body.get("k3_components") is not None:
    company = await _company_framework(ctx.session, ctx.company_id)
    existing = await closing.get_asset(ctx.session, ctx.company_id, asset_id)
    if not company or company.get("accounting_framework") != "k3":
      return _k3_required()
    if not existing:
      return _asset_not_found()
    # Validate against the cost that will be in effect after this PATCH: a body that changes acquisition_cost and
    # k3_components together must sum to the NEW cost, not the stored one.
    cost = to_double(body["acquisition_cost"]) if "acquisition_cost" in body else _number(existing["acquisition_cost"])
    errors = closing.validate_components({"acquisition_cost": cost, "k3_components": to_js_value(body["k3_components"])})["errors"]
    if errors:
      return _json({"error": {"code": "INVALID_K3_COMPONENTS", "message": " ".join(errors)}}, 400)

  # K2_EXCLUDED_ACCOUNT gate: when the patch touches the category or the asset/accumulated accounts, the asset must
  # not END UP on an account the BAS reference flags k2_excluded ("Ej K2") unless the company applies K3. The final
  # accounts mirror update_asset()'s resolution: a category change without explicit accounts realigns the triple to
  # the new category's framework-aware defaults. Patches that leave category and accounts alone skip the gate, so
  # legacy assets already sitting on an excluded account stay editable.
  touches_accounts = "category" in body or "bas_asset_account" in body or "bas_accumulated_account" in body
  if touches_accounts:
    company = await _company_framework(ctx.session, ctx.company_id)
    existing = await closing.get_asset(ctx.session, ctx.company_id, asset_id)
    if not company or company.get("accounting_framework") != "k3":
      if not existing:
        return _asset_not_found()
      final_category = _coalesce(body.get("category"), existing["category"])
      category_defaults_apply = (
        "category" in body
        and body["category"] != existing["category"]
        and "bas_asset_account" not in body
        and "bas_accumulated_account" not in body
        and "bas_expense_account" not in body
      )
      defaults = closing.default_accounts_for_category(final_category, _framework(company))
      excluded = closing.find_k2_excluded_account(
        [
          _coalesce(body.get("bas_asset_account"), defaults["asset"] if category_defaults_apply else existing.get("bas_asset_account")),
          _coalesce(body.get("bas_accumulated_account"), defaults["accumulated"] if category_defaults_apply else existing.get("bas_accumulated_account")),
        ]
      )
      if excluded:
        return _k2_excluded(excluded, _entity_type(company))

  try:
    asset = await closing.update_asset(ctx.session, ctx.company_id, asset_id, body)
    return _json({"data": asset})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.delete("/assets/{asset_id}", summary="Delete a never-posted asset", response_model=None)
@with_route_context("assets.delete", require_write=True)
async def delete_asset(ctx: RouteContext, asset_id: str) -> Response:
  """Remove a register row that never reached the books. The service refuses (409 ASSET_DELETE_BLOCKED) once
  depreciation is posted or the asset is disposed: those rows are räkenskapsinformation and leave through disposal
  or storno only. No voucher is touched either way."""
  try:
    deleted = await closing.delete_never_posted_asset(ctx.session, ctx.company_id, asset_id)
    ctx.log.info(
      "asset removed from register (never posted)",
      assetId=str(deleted["id"]),
      name=deleted.get("name"),
      acquisitionCost=to_js_value(deleted.get("acquisition_cost")),
    )
    return _json({"data": {"id": deleted["id"], "deleted": True}})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.post("/assets/{asset_id}/dispose", summary="Dispose of an asset", response_model=None)
@with_route_context("assets.dispose", require_write=True)
async def dispose_asset(request: Request, ctx: RouteContext, asset_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, closing.DisposeAssetSchema))
  except ValidationFailed as failed:
    return failed.response
  try:
    result = await closing.dispose_asset(ctx.session, ctx.company_id, ctx.user.id, asset_id, body)
    return _json({"data": result})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)
