# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""The Inkorg routes (ports of src/app/api/inkorg/**/route.ts, documents.api.04), at Accounted's paths minus /api:

  GET    /inkorg/expectations                    Väntas senare and På väg for Saknar underlag
  GET    /inkorg/page                            what the /inkorg page decided on the server (documents.web.01)
  POST   /inkorg/items/{id}/book                 book an item by the plan its preview token pins
  GET    /inkorg/items/{id}/booking-plan         the one-click plan and its preview token
  POST   /inkorg/items/{id}/companion            the receipt follows its booked invoice
  POST   /inkorg/items/{id}/register-and-settle  register an item as a supplier invoice and settle it on a bank row
  POST   /inkorg/items/remove                    take inbox items out of the Inkorg
  GET    /inkorg/items/removed                   Senast borttagna
  POST   /inkorg/items/restore                   put a removed item back
  GET    /inkorg/portals                         the company's supplier portals
  POST   /inkorg/portals                         store a supplier's portal from a purchase
  PATCH  /inkorg/portals/{id}                    a new link for a portal
  DELETE /inkorg/portals/{id}                    take a portal away

They register on the documents router (api.documents.endpoints). The operations behind them are called through their
modules (agent's lib/operations, the documents block's own), so their owners replace the stubs in place.
"""

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.common.api_schemas.banking import (
  BookInboxItemOneClickSchema,
  CreateCompanyPortalSchema,
  FollowInboxCompanionSchema,
  InboxItemBookingPlanQuerySchema,
  RegisterAndSettleInboxItemSchema,
  RemoveInboxItemsSchema,
  RestoreInboxItemSchema,
  UpdateCompanyPortalSchema,
)
from api.common.dates import today_iso_stockholm
from api.common.errors import error_response_from_code
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.structured_errors import get_error_entry
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.companies.entity_type import resolve_company_entity_type
from api.companies.modules.capabilities import CompanyCapabilities, load_company_capabilities
from api.documents import expectations, expectations_read, inbox_item_actions, inbox_page, inkorg_startable, portal_service, repository
from api.documents.endpoints import router
from api.documents.operation_context import OperationContext
from api.parties import vendor_logos
from api.transactions import purchases_without_underlag


def _json(body: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(body), status_code=status_code)


def _op_ctx(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


def _field(outcome: Any, *names: str) -> Any:
  for name in names:
    value = outcome.get(name) if isinstance(outcome, dict) else getattr(outcome, name, None)
    if value is not None:
      return value
  return None


def _session_outcome(outcome: Any, ctx: RouteContext) -> Response:
  """An operation outcome in the dashboard's envelope: a failure through sessionFailureResponse, a dry run's preview,
  else the data."""
  if not _field(outcome, "ok"):
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if _field(outcome, "dryRun", "dry_run"):
    return _json({"data": _field(outcome, "preview")})
  return _json({"data": _field(outcome, "data")})


# ── GET /inkorg/expectations ─────────────────────────────────────────────────────────────────────────────────────


@router.get("/inkorg/expectations", summary="What the Inkorg expects to arrive", response_model=None)
@with_route_context("inkorg.expectations")
async def get_expectations(ctx: RouteContext) -> Response:
  """What the Saknar underlag view needs beyond the purchases: the next document from each supplier that bills on a
  regular cadence, due within the next 45 days (Väntas senare), and the purchases whose document usually arrives by
  itself and is still within the days it usually takes (På väg). Each expectation carries the vendor's stored icon as
  logo_url (none stored: None). Computed from the company's own bank rows and supplier invoices, never from extracted
  agreements; the open purchases are the same read GET /purchases lists. Read only: nothing is stored, nobody is
  notified."""
  today = today_iso_stockholm()
  patterns = await expectations_read.load_expectations(ctx.session, ctx.company_id, today)
  open_purchases = await purchases_without_underlag.fetch_purchases_without_underlag(ctx.session, ctx.company_id)
  upcoming = await expectations.upcoming_expectations(ctx.session, patterns, today)
  logos = await vendor_logos.vendor_logo_urls([{"key": e["key"], "name": e["counterparty"]} for e in upcoming], session=ctx.session)
  data: expectations.ExpectationsResponse = {
    "horizon_days": expectations.HORIZON_DAYS,
    "expectations": [{**e, "logo_url": logos.get(e["key"])} for e in upcoming],
    "on_the_way": expectations.purchases_on_the_way(open_purchases, patterns, today),
  }
  return _json({"data": data})


# ── GET /inkorg/page ─────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/inkorg/page", summary="Whether the company's inbox is the Inkorg, and what it may start", response_model=None)
@with_route_context("inkorg.page")
async def get_inkorg_page(ctx: RouteContext) -> Response:
  """What Accounted's /inkorg server page (src/app/(dashboard)/inkorg/page.tsx) decided before it rendered, for the
  web route: `why` the company's inbox is not the new page (lib/inkorg/inbox-page.ts; None when it is), and for the
  new page what the company can start and the owner's account (lib/inkorg/startable.ts). The web route answers
  `no_extension` with its not-found page, any other reason with the workspace's address.

  Outside the rollout nothing is read. The capabilities are read without the obligation probe, and only when the
  answer is the new page; a failed read counts every package on, as the start gate does. The legal form is the
  settings row's, else the canonical companies row's, never a guess: a failed read is unknown."""
  settings_row: dict[str, Any] | None = None

  async def settings() -> dict[str, Any]:
    nonlocal settings_row
    if settings_row is None:
      settings_row = (await repository.read_dashboard_settings(ctx.session, ctx.company_id)).first or {}
    return settings_row

  async def is_sandbox() -> bool:
    return (await settings()).get("is_sandbox") is True

  why = await inbox_page.why_not_new_inbox(inbox_page.company_inbox_reads(ctx.session, ctx.company_id, is_sandbox))
  if why is not None:
    return _json({"data": {"why": why, "startable": None, "owner_account": None}})

  capabilities: CompanyCapabilities | None
  try:
    async with ctx.session.begin_nested():
      capabilities = await load_company_capabilities(ctx.session, ctx.company_id, obligations=False)
  except Exception:
    capabilities = None
  row = await settings()
  entity_type: str | None
  try:
    async with ctx.session.begin_nested():
      entity_type = await resolve_company_entity_type(ctx.session, ctx.company_id, row.get("entity_type"))
  except Exception:
    entity_type = None
  company = inkorg_startable.inkorg_company(capabilities, {"entity_type": entity_type, "accounting_method": row.get("accounting_method")})
  return _json({"data": {"why": None, "startable": company["startable"], "owner_account": company["owner_account"]}})


# ── The item doors ───────────────────────────────────────────────────────────────────────────────────────────────


@router.post("/inkorg/items/{id}/book", summary="Book an inbox item by its plan", response_model=None)
@with_route_context("inkorg.book", require_write=True)
async def book_item(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, BookInboxItemOneClickSchema, log=ctx.log, operation="inkorg.book")
  except ValidationFailed as failed:
    return failed.response
  outcome = await operations.book_inkorg_item(_op_ctx(ctx), id, body, request_id=ctx.request_id)
  if not outcome["ok"]:
    return outcome["response"]
  return _json({"data": outcome["data"]})


@router.get("/inkorg/items/{id}/booking-plan", summary="The one-click booking plan", response_model=None)
@with_route_context("inkorg.booking_plan")
async def booking_plan(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    query = validate_query(request.query_params, InboxItemBookingPlanQuerySchema, log=ctx.log, operation="inkorg.booking_plan")
  except ValidationFailed as failed:
    return failed.response
  outcome = await operations.read_inkorg_booking_plan(_op_ctx(ctx), id, query)
  return _session_outcome(outcome, ctx)


@router.post("/inkorg/items/{id}/companion", summary="The receipt follows its invoice", response_model=None)
@with_route_context("inkorg.companion", require_write=True)
async def follow_companion(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, FollowInboxCompanionSchema, log=ctx.log, operation="inkorg.companion")
  except ValidationFailed as failed:
    return failed.response
  outcome = await operations.follow_invoice_with_receipt(ctx.session, ctx.company_id, ctx.user.id, id, str(body.receipt_item_id))
  return _session_outcome(outcome, ctx)


@router.post("/inkorg/items/{id}/register-and-settle", summary="Register an item and settle it on a bank row", response_model=None)
@with_route_context("inkorg.register_and_settle", require_write=True)
async def register_and_settle(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, RegisterAndSettleInboxItemSchema, log=ctx.log, operation="inkorg.register_and_settle")
  except ValidationFailed as failed:
    return failed.response
  outcome = await operations.register_and_settle_inbox_item(_op_ctx(ctx), id, body, request_id=ctx.request_id)
  if not outcome["ok"]:
    return outcome["response"]
  warnings = outcome.get("warnings") or []
  return _json({"data": outcome["data"], **({"warnings": warnings} if warnings else {})})


@router.post("/inkorg/items/remove", summary="Take inbox items out of the Inkorg", response_model=None)
@with_route_context("inkorg.remove_items", require_write=True)
async def remove_items(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, RemoveInboxItemsSchema, log=ctx.log, operation="inkorg.remove_items")
  except ValidationFailed as failed:
    return failed.response
  outcomes = await inbox_item_actions.delete_inbox_items(_op_ctx(ctx), [str(item_id) for item_id in body.inbox_item_ids])
  results: list[dict[str, Any]] = []
  for outcome in outcomes:
    if outcome.get("removed"):
      results.append(dict(outcome))
      continue
    entry = get_error_entry(outcome.get("code") or "") or get_error_entry("UNKNOWN_ERROR")
    results.append({**outcome, "message": entry.message_sv if entry else "", "message_en": entry.message_en if entry else ""})
  removed = sum(1 for result in results if result.get("removed"))
  ctx.log.info("inbox items removed", asked=len(results), removed=removed, refused=len(results) - removed)
  return _json({"data": {"results": results, "removed": removed, "refused": len(results) - removed}})


@router.get("/inkorg/items/removed", summary="The removed inbox items", response_model=None)
@with_route_context("inkorg.removed_items")
async def removed_items(ctx: RouteContext) -> Response:
  outcome = await operations.list_removed_inbox_items(_op_ctx(ctx))
  return _session_outcome(outcome, ctx)


@router.post("/inkorg/items/restore", summary="Put a removed inbox item back", response_model=None)
@with_route_context("inkorg.restore_item", require_write=True)
async def restore_item(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, RestoreInboxItemSchema, log=ctx.log, operation="inkorg.restore_item")
  except ValidationFailed as failed:
    return failed.response
  outcome = await operations.restore_inbox_item(_op_ctx(ctx), str(body.inbox_item_id))
  return _session_outcome(outcome, ctx)


# ── /inkorg/portals ──────────────────────────────────────────────────────────────────────────────────────────────


def _portal_outcome(outcome: dict[str, Any], ctx: RouteContext) -> Response:
  if not outcome["ok"]:
    return error_response_from_code(outcome["code"], ctx.log, request_id=ctx.request_id)
  return _json({"data": outcome["data"]})


@router.get("/inkorg/portals", summary="The company's supplier portals", response_model=None)
@with_route_context("inkorg.portals.list")
async def list_portals(ctx: RouteContext) -> Response:
  return _json({"data": await portal_service.list_company_portals(ctx.session, ctx.company_id)})


@router.post("/inkorg/portals", summary="Store a supplier's portal", response_model=None)
@with_route_context("inkorg.portals.create", require_write=True)
async def create_portal(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, CreateCompanyPortalSchema, log=ctx.log, operation="inkorg.portals.create")
  except ValidationFailed as failed:
    return failed.response
  outcome = await portal_service.create_company_portal(ctx.session, ctx.company_id, ctx.user.id, {"transactionId": str(body.transaction_id), "url": body.url})
  return _portal_outcome(outcome, ctx)


@router.patch("/inkorg/portals/{id}", summary="A new link for a portal", response_model=None)
@with_route_context("inkorg.portals.update", require_write=True)
async def update_portal(request: Request, ctx: RouteContext, id: str) -> Response:
  # The body is read before the id: a bad body is a 400 whatever the id.
  try:
    body = await validate_body(request, UpdateCompanyPortalSchema, log=ctx.log, operation="inkorg.portals.update")
  except ValidationFailed as failed:
    return failed.response
  if not is_uuid(id):
    return error_response_from_code("INKORG_PORTAL_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  outcome = await portal_service.update_company_portal(ctx.session, ctx.company_id, id, body.url)
  return _portal_outcome(outcome, ctx)


@router.delete("/inkorg/portals/{id}", summary="Take a portal away", response_model=None)
@with_route_context("inkorg.portals.delete", require_write=True)
async def delete_portal(ctx: RouteContext, id: str) -> Response:
  if not is_uuid(id):
    return error_response_from_code("INKORG_PORTAL_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  outcome = await portal_service.delete_company_portal(ctx.session, ctx.company_id, id)
  return _portal_outcome(outcome, ctx)
