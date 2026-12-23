"""Fixed-asset register routes (ports of src/app/api/assets/route.ts, [id]/route.ts and [id]/dispose/route.ts,
assets.api.01, and of the [id] subroutes and car-benefits/route.ts, assets.api.02):

  GET    /assets                 the register (`?active=true`: not disposed), each row annotated with
                                 has_posted_depreciation and deletable
  POST   /assets                 create an asset (K3 component and K2 Ej-K2 account gates first)
  GET    /assets/{id}            one asset, annotated as in the list
  PATCH  /assets/{id}            update an asset (the same gates, judged on the row as it will end up)
  DELETE /assets/{id}            remove a register row that never reached the books
  POST   /assets/{id}/dispose    sell, scrap or transfer an asset (one atomic disposal voucher)
  POST   /assets/{id}/components                          register a tillkommande K3 component (no voucher)
  PATCH  /assets/{id}/components/{component_id}           change a component
  DELETE /assets/{id}/components/{component_id}           remove a component that never reached the books
  POST   /assets/{id}/components/{component_id}/replace   derecognise a component, register the replacing one
  POST   /assets/{id}/value-adjustments                   nedskrivning or its reversal, on a balansdag
  PUT    /assets/{id}/tax-plan                            the tax depreciation plan of a building
  PUT    /assets/{id}/transition-split                    the K3 35.18 split on components
  PATCH  /assets/{id}/identification                      fastighetsbeteckning, registration number and the like
  GET    /assets/car-benefits                             the bilförmåner a vehicle can be linked to

The register's contracts, rules and service are the closing module's (api.closing.service: asset-api.ts,
asset-service.ts, k3-components.ts, k2-account-guard.ts; the subroutes' services are api.closing.asset_*); until
closing lands its functions are stubs. The gates are the route files' own inline code, not asset-api.ts'
checkCreateAssetGates/checkUpdateAssetGates: their bodies differ (no message_en on K3_REQUIRED_FOR_COMPONENTS, no
details on K2_EXCLUDED_ACCOUNT). Accounted's ensureInitialized() has no counterpart: event handlers register at import
(PLAN 4.5).
"""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.agent import service as operations
from api.assets import repository
from api.closing import asset_building_tax, asset_components, asset_identification, asset_transition_split, asset_value_adjustments
from api.closing import service as closing
from api.common.errors import error_response
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZBool, zod_output
from api.companies.accounting_framework import framework_on_date

router = APIRouter(tags=["assets"])

_ASSET_ID_PARAMS = {"asset_id": "ASSET_NOT_FOUND"}

_COMPONENT_ID_PARAMS = {"asset_id": "ASSET_NOT_FOUND", "component_id": "ASSET_COMPONENT_NOT_FOUND"}

_K3_REQUIRED_MESSAGE = "Komponentuppdelning (k3_components) kräver att företaget tillämpar K3 (BFNAR 2012:1)."


class ReplaceComponentBody(closing.ReplaceComponentSchema):
  # True: answer the voucher the replacement would post, post nothing.
  dry_run: ZBool = OMIT


class ValueAdjustmentBody(closing.ValueAdjustmentSchema):
  # True: answer the voucher the write-down would post, post nothing.
  dry_run: ZBool = OMIT


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(to_js_value(data), status_code=status_code)


def _asset_not_found() -> JSONResponse:
  return _json({"error": {"code": "ASSET_NOT_FOUND"}}, 404)


def _k3_required() -> JSONResponse:
  return _json({"error": {"code": "K3_REQUIRED_FOR_COMPONENTS", "message": _K3_REQUIRED_MESSAGE}}, 422)


def _k2_excluded(excluded: Any, entity_type: str | None) -> JSONResponse:
  messages = closing.k2_excluded_account_messages(excluded, entity_type)
  return _json({"error": {"code": "K2_EXCLUDED_ACCOUNT", "message": messages["message_sv"], "message_en": messages["message_en"]}}, 422)


def _outcome(outcome: Any, ctx: RouteContext) -> Response:
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return _json({"data": outcome.preview if outcome.dry_run else outcome.data})


async def _entity_type(session: AsyncSession, company_id: UUID) -> str | None:
  """`.from('companies').select('entity_type').eq('id', companyId).single()`'s entity_type, None when the read fails
  (the routes read no error)."""
  # A savepoint, so a failed read leaves the request's transaction usable (supabase-js's reads were independent).
  try:
    async with session.begin_nested():
      return (await session.execute(text("SELECT entity_type FROM companies WHERE id = :id"), {"id": company_id})).scalar_one_or_none()
  except DBAPIError:
    return None


async def _framework_of(ctx: RouteContext, body: dict[str, Any], existing: dict[str, Any] | None) -> str:
  """The framework of the year the asset was acquired in (after the patch), not the company's latest: a next year
  elected K3 leaves the current year K2 (BFNAR 2016:10 10.2)."""
  acquired_on = _coalesce(body.get("acquisition_date"), existing.get("acquisition_date") if existing else None)
  return await framework_on_date(ctx.session, ctx.company_id, str(acquired_on) if acquired_on is not None else None)


def _coalesce(value: Any, fallback: Any) -> Any:
  """JS `value ?? fallback`."""
  return fallback if value is None else value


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
  # Framework gates, on the framework of the year the asset is acquired in:
  # 1. K3_REQUIRED_FOR_COMPONENTS: K3 component depreciation is only meaningful when the company applies K3. Reject
  #    the write with 422 rather than silently dropping the field, so the user knows their input was discarded.
  # 2. K2_EXCLUDED_ACCOUNT: accounts flagged k2_excluded ("Ej K2") in the BAS reference may not carry assets under
  #    K2. Checked on the RESOLVED accounts, mirroring what createAsset() will persist: an explicit override, or the
  #    framework-aware category default (a non-K3 company's immaterial default is the acquired pair 1090/1099, which
  #    is lawful, so only a deliberate override can trip this). The guard supplies the message.
  framework = await framework_on_date(ctx.session, ctx.company_id, body["acquisition_date"])
  is_k3_company = framework == "k3"
  if body.get("k3_components") is not None and not is_k3_company:
    return _k3_required()
  if not is_k3_company:
    defaults = closing.default_accounts_for_category(body["category"], framework)
    excluded = closing.find_k2_excluded_account(
      [_coalesce(body.get("bas_asset_account"), defaults["asset"]), _coalesce(body.get("bas_accumulated_account"), defaults["accumulated"])]
    )
    if excluded:
      return _k2_excluded(excluded, await _entity_type(ctx.session, ctx.company_id))
  try:
    asset = await closing.create_asset(ctx.session, ctx.company_id, ctx.user.id, body)
    return _json({"data": asset})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


# Declared before /assets/{asset_id}, which would match it.
@router.get("/assets/car-benefits", summary="List the car benefits a vehicle can be linked to", response_model=None)
@with_route_context("assets.car-benefits.list")
async def list_car_benefits(ctx: RouteContext) -> Response:
  """Behind the Bolaget rollout (404 COMMITMENTS_UNAVAILABLE outside it)."""
  return _outcome(await asset_identification.list_car_benefits(ctx.session, ctx.company_id), ctx)


@router.get("/assets/{asset_id}", summary="Get an asset", response_model=None)
@with_route_context("assets.get", uuid_params=_ASSET_ID_PARAMS)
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
@with_route_context("assets.update", require_write=True, uuid_params=_ASSET_ID_PARAMS)
async def update_asset(request: Request, ctx: RouteContext, asset_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, closing.UpdateAssetSchema))
  except ValidationFailed as failed:
    return failed.response

  # K3 component depreciation gating + cross-sum check. The schema cannot see the existing asset's
  # acquisition_cost, so both the framework check and the sum validation run here before update_asset().
  if body.get("k3_components") is not None:
    existing = await closing.get_asset(ctx.session, ctx.company_id, asset_id)
    if await _framework_of(ctx, body, existing) != "k3":
      return _k3_required()
    if not existing:
      return _asset_not_found()
    # The plan update_asset() writes from, judged on the asset as it will end up: a body that changes acquisition_cost
    # and k3_components together must sum to the NEW cost, an existing component is named by its component_id.
    try:
      closing.plan_component_patch(existing, body)
    except closing.AssetComponentsInvalidError as err:
      return _json({"error": {"code": "INVALID_K3_COMPONENTS", "message": " ".join(err.errors)}}, 400)
    except Exception as err:
      return error_response(err, ctx.log, request_id=ctx.request_id)

  # K2_EXCLUDED_ACCOUNT gate: when the patch touches the category or the asset/accumulated accounts, the asset must
  # not END UP on an account the BAS reference flags k2_excluded ("Ej K2") unless the company applies K3. The final
  # accounts mirror update_asset()'s resolution: a category change without explicit accounts realigns the triple to
  # the new category's framework-aware defaults. Patches that leave category and accounts alone skip the gate, so
  # legacy assets already sitting on an excluded account stay editable.
  touches_accounts = "category" in body or "bas_asset_account" in body or "bas_accumulated_account" in body
  if touches_accounts:
    existing = await closing.get_asset(ctx.session, ctx.company_id, asset_id)
    framework = await _framework_of(ctx, body, existing)
    if framework != "k3":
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
      defaults = closing.default_accounts_for_category(final_category, framework)
      excluded = closing.find_k2_excluded_account(
        [
          _coalesce(body.get("bas_asset_account"), defaults["asset"] if category_defaults_apply else existing.get("bas_asset_account")),
          _coalesce(body.get("bas_accumulated_account"), defaults["accumulated"] if category_defaults_apply else existing.get("bas_accumulated_account")),
        ]
      )
      if excluded:
        return _k2_excluded(excluded, await _entity_type(ctx.session, ctx.company_id))

  try:
    asset = await closing.update_asset(ctx.session, ctx.company_id, asset_id, body, user_id=ctx.user.id)
    return _json({"data": asset})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.delete("/assets/{asset_id}", summary="Delete a never-posted asset", response_model=None)
@with_route_context("assets.delete", require_write=True, uuid_params=_ASSET_ID_PARAMS)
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


@router.post("/assets/{asset_id}/components", summary="Register a component on a K3 component asset", response_model=None)
@with_route_context("assets.components.add", require_write=True)
async def add_component(request: Request, ctx: RouteContext, asset_id: str) -> Response:
  """Register a tillkommande component on a K3 component asset (BFNAR 2012:1 17.5). No voucher: the expenditure is
  already on the asset account."""
  try:
    body = zod_output(await validate_body(request, closing.AddComponentSchema))
  except ValidationFailed as failed:
    return failed.response
  try:
    asset = await asset_components.add_asset_component(ctx.session, ctx.company_id, ctx.user.id, asset_id, body)
    return _json({"data": asset})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.patch("/assets/{asset_id}/components/{component_id}", summary="Update a component", response_model=None)
@with_route_context("assets.components.update", require_write=True, uuid_params=_COMPONENT_ID_PARAMS)
async def update_component(request: Request, ctx: RouteContext, asset_id: str, component_id: str) -> Response:
  """Name, useful life and salvage value always (a changed estimate applies from now on); cost, dates and opening only
  until the component's depreciation has posted (409 ASSET_CORRECTION_BLOCKED)."""
  try:
    body = zod_output(await validate_body(request, closing.UpdateComponentSchema))
  except ValidationFailed as failed:
    return failed.response
  try:
    asset = await asset_components.update_asset_component(ctx.session, ctx.company_id, asset_id, component_id, body)
    return _json({"data": asset})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.delete("/assets/{asset_id}/components/{component_id}", summary="Delete a never-posted component", response_model=None)
@with_route_context("assets.components.delete", require_write=True, uuid_params=_COMPONENT_ID_PARAMS)
async def delete_component(ctx: RouteContext, asset_id: str, component_id: str) -> Response:
  """Remove a component that never reached the books."""
  try:
    asset = await asset_components.delete_asset_component(ctx.session, ctx.company_id, asset_id, component_id)
    return _json({"data": asset})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.post("/assets/{asset_id}/components/{component_id}/replace", summary="Replace a component", response_model=None)
@with_route_context("assets.components.replace", require_write=True)
async def replace_component(request: Request, ctx: RouteContext, asset_id: str, component_id: str) -> Response:
  """Replace a component (K3 17.5, 17.21A): one voucher takes the replaced component's carrying amount off the books
  (its depreciation to date, its accumulated depreciation and cost, the rest as a loss) and the replacing component is
  registered. dry_run answers the plan the confirm dialog shows."""
  try:
    body = zod_output(await validate_body(request, ReplaceComponentBody))
  except ValidationFailed as failed:
    return failed.response
  dry_run = body.pop("dry_run", False)
  try:
    if dry_run:
      preview = await asset_components.preview_component_replacement(ctx.session, ctx.company_id, asset_id, component_id, body)
      return _json({"data": closing.replacement_preview_view(preview)})
    result = await asset_components.replace_asset_component(ctx.session, ctx.company_id, ctx.user.id, asset_id, component_id, body)
    return _json({"data": {"asset": result["asset"], "journal_entry_id": result["entry"]["id"], "new_component_id": result["new_component_id"]}})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.post("/assets/{asset_id}/value-adjustments", summary="Write an asset down or reverse a write-down", response_model=None)
@with_route_context("assets.value_adjustments.create", require_write=True)
async def create_value_adjustment(request: Request, ctx: RouteContext, asset_id: str) -> Response:
  """Write an asset down to its recoverable amount, or reverse an earlier write-down (ÅRL 4 kap. 5 §, K3 27), on a
  balansdag: one voucher (77xx against 12x8) and the register rows in one transaction. dry_run answers the plan the
  confirm dialog shows."""
  try:
    body = zod_output(await validate_body(request, ValueAdjustmentBody))
  except ValidationFailed as failed:
    return failed.response
  dry_run = body.pop("dry_run", False)
  try:
    if dry_run:
      preview = await asset_value_adjustments.preview_value_adjustment(ctx.session, ctx.company_id, asset_id, body)
      return _json({"data": closing.value_adjustment_preview_view(preview)})
    result = await asset_value_adjustments.post_value_adjustment(ctx.session, ctx.company_id, ctx.user.id, asset_id, body)
    return _json({"data": {"asset": result["asset"], "journal_entry_id": result["entry"]["id"], "amount": result["preview"]["amount"]}})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.put("/assets/{asset_id}/tax-plan", summary="Set the tax depreciation plan of a building", response_model=None)
@with_route_context("assets.tax_plan.update", require_write=True)
async def set_tax_plan(request: Request, ctx: RouteContext, asset_id: str) -> Response:
  """State the tax depreciation plan of a building or markanläggning (IL 19 kap. 5-5 a §§, 20 kap. 5 §): the
  percentage a year, the day it starts and the primäravdrag. It drives INK2S 4.9 and the K3 deferred tax; a null rate
  clears it."""
  try:
    body = zod_output(await validate_body(request, asset_building_tax.TaxPlanSchema))
  except ValidationFailed as failed:
    return failed.response
  try:
    asset = await asset_building_tax.set_asset_tax_plan(ctx.session, ctx.company_id, asset_id, body)
    return _json({"data": asset})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.put("/assets/{asset_id}/transition-split", summary="Split an asset on components at the K3 transition", response_model=None)
@with_route_context("assets.transition_split", require_write=True)
async def split_at_transition(request: Request, ctx: RouteContext, asset_id: str) -> Response:
  """Split a plain asset on significant components at the transition to K3 (K3 35.18): each component's carrying
  amount at the transition date and its useful life. The split books nothing. An empty list undoes it while nothing is
  posted per component."""
  try:
    body = zod_output(await validate_body(request, asset_transition_split.TransitionSplitSchema))
  except ValidationFailed as failed:
    return failed.response
  try:
    asset = await asset_transition_split.split_asset_at_transition(ctx.session, ctx.company_id, asset_id, body)
    return _json({"data": asset})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.patch("/assets/{asset_id}/identification", summary="Update what identifies a building or a vehicle", response_model=None)
@with_route_context("assets.identification.update", require_write=True)
async def update_identification(request: Request, ctx: RouteContext, asset_id: str) -> Response:
  """A building's fastighetsbeteckning and taxeringsvärde, a vehicle's registration number and bilförmån. Never part of
  the depreciation basis. Behind the Bolaget rollout."""
  try:
    body = zod_output(await validate_body(request, asset_identification.AssetIdentificationSchema))
  except ValidationFailed as failed:
    return failed.response
  return _outcome(await asset_identification.update_asset_identification(ctx.session, ctx.company_id, asset_id, body), ctx)
