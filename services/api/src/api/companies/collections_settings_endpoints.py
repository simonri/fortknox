"""The collections (inkasso) settings routes (tenancy.api.05):

  GET/PATCH  /settings/collections               the settings page's state; the live connection's rules
  POST       /settings/collections/consent       an owner or admin agrees to the provider's terms and data sharing
  POST       /settings/collections/onboarding    "Skicka ansökan"
  POST       /settings/collections/signature     start the signature of the provider's agreement
  POST       /settings/collections/terms         accept the provider's terms in a newer version
  POST       /settings/collections/refresh       "Uppdatera status"
  POST       /settings/collections/cancel        "Avbryt aktiveringen"
  POST       /settings/collections/disconnect    "Avsluta kopplingen"

The collections services are invoicing's (src/lib/collections) and stubs until it lands (api.invoices.collections,
stubs/tenancy.csv). Starting work (consent, onboarding, signature, terms, turning delivery on, the daily batch) passes
the start gates; stopping work (cancel, disconnect, refresh, the other rules) never does, so a kill switch or a lapsed
plan cannot keep an activation alive.
"""

from collections.abc import Mapping
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.auth import service as auth_service
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.companies.router import router
from api.companies.trusted_origin import resolve_request_app_origin
from api.invoices import collections

NO_STORE = {"Cache-Control": "no-store"}


def _get(value: Any, key: str) -> Any:
  if value is None:
    return None
  return value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)


def _given(body: Any, key: str) -> bool:
  """The key is present in the parsed body (zod's `!== undefined`)."""
  if isinstance(body, Mapping):
    return key in body
  return key in getattr(body, "model_fields_set", ())


async def _validated(request: Request, schema: Any, ctx: RouteContext, operation: str) -> Any:
  return await validate_body(request, schema, log=ctx.log, operation=operation)


@router.get("/settings/collections", summary="The collections settings page's state", response_model=None)
@with_route_context("collections.settings.get")
async def get_collections_settings(ctx: RouteContext) -> Response:
  """Everything the settings page renders from. Any member may read it (the page shows the status); the activation
  form's prefill (company details, payout accounts) is returned only to an owner or admin, and only while the
  application has not been sent. The provider's profile comes from the Connect catalogue, or the fake's for a sandbox
  or local development."""
  env = collections.read_collections_env()
  availability = await collections.get_collections_availability(ctx.session, ctx.company_id, env=env)
  row = await collections.load_live_connection(ctx.session, ctx.company_id)
  can_manage = await auth_service.is_company_admin(ctx.session, ctx.company_id)
  route = _get(row, "route") or collections.choose_collections_route(
    sandbox=_get(availability, "sandbox"), fake_adapter_requested=_get(env, "fakeAdapterRequested")
  )
  shown = _get(availability, "start") != "hidden" or row is not None
  entry = await collections.get_collections_provider(route) if shown else None
  activation = (
    await collections.load_activation_context(ctx.session, ctx.company_id)
    if can_manage and _get(availability, "start") != "hidden" and (row is None or (not _get(row, "submitted_at") and not _get(row, "connection_handle")))
    else None
  )
  return JSONResponse(
    {
      "data": {
        "availability": availability,
        "connection": collections.connection_view(row) if row is not None else None,
        "provider": {"profile": _get(entry, "provider"), "features": _get(entry, "features")} if entry else None,
        "activation": activation,
        "canManage": can_manage,
      }
    },
    headers=NO_STORE,
  )


@router.patch("/settings/collections", summary="Change the live collections connection's rules", response_model=None)
@with_route_context("collections.settings.update", require_admin=True)
async def update_collections_settings(request: Request, ctx: RouteContext) -> Response:
  """Change the rules of the live connection (minimum amount, first step, the reminder fee and late interest the
  company's terms allow, delivery, the daily batch and its days). Turning delivery on and choosing the daily batch are
  start work and pass their gates; turning the batch off withdraws the batch waiting for approval; everything else
  serves a connection that exists."""
  try:
    body = await _validated(request, collections.settings_patch_schema(), ctx, "collections.settings.update")
  except ValidationFailed as failed:
    return failed.response
  env = collections.read_collections_env()
  if _given(body, "distributionEnabled") and _get(body, "distributionEnabled") is True:
    current = await collections.load_live_connection(ctx.session, ctx.company_id)
    if current is not None and not _get(current, "distribution_enabled"):
      refused = await collections.collections_route_gate(ctx, "delivery_settings", env)
      if refused is not None:
        return refused
  # Choosing the daily batch, or its days, is start work; turning it off never is.
  if _get(body, "ladderMode") == "staged" or _given(body, "ladderDaysAfterDue"):
    refused = await collections.collections_route_gate(ctx, "ladder_settings", env)
    if refused is not None:
      return refused
  try:
    return collections.connection_response(await collections.update_connection_settings(collections.route_service_deps(ctx, env), body))
  except Exception as error:
    return await collections.connection_error_response(error, ctx)


async def _start_work(request: Request, ctx: RouteContext, schema: Any, operation: str, act: Any) -> Response:
  """A start-gated action: the body, the activation gate, then the connection service."""
  try:
    body = await _validated(request, schema, ctx, operation)
  except ValidationFailed as failed:
    return failed.response
  env = collections.read_collections_env()
  refused = await collections.collections_route_gate(ctx, "activation", env)
  if refused is not None:
    return refused
  try:
    return await act(collections.route_service_deps(ctx, env), body)
  except Exception as error:
    return await collections.connection_error_response(error, ctx)


@router.post("/settings/collections/consent", summary="Consent to the collections provider's terms", response_model=None)
@with_route_context("collections.settings.consent", require_admin=True)
async def collections_consent(request: Request, ctx: RouteContext) -> Response:
  """An owner or admin has read the provider's terms and agrees to share customer data with it. Creates the
  connection row (connecting, not started) with the terms version, the data processing terms version, who and when.
  Nothing leaves the app here."""

  async def act(deps: Any, body: Any) -> Response:
    return collections.connection_response(await collections.record_consent(deps, body))

  return await _start_work(request, ctx, collections.consent_body_schema(), "collections.settings.consent", act)


@router.post("/settings/collections/onboarding", summary="Send the collections application", response_model=None)
@with_route_context("collections.settings.onboarding", require_admin=True)
async def collections_onboarding(request: Request, ctx: RouteContext) -> Response:
  """ "Skicka ansökan". The company's details, know-your-customer answers and rules go to the provider through Connect;
  the rules are stored on the connection first. A timeout leaves the application submitted and the status poll
  finishes it (Connect gives onboarding 120 s and the adapter waits 130 s for it)."""

  async def act(deps: Any, body: Any) -> Response:
    return collections.connection_response(await collections.submit_onboarding(deps, body))

  return await _start_work(request, ctx, collections.onboarding_body_schema(), "collections.settings.onboarding", act)


@router.post("/settings/collections/signature", summary="Start the signature of the collections agreement", response_model=None)
@with_route_context("collections.settings.signature", require_admin=True)
async def collections_signature(request: Request, ctx: RouteContext) -> Response:
  """Start the signature of the provider's agreement. sendToSigner false answers a signUrl the admin opens in a new
  tab; true has the provider mail the link to a firmatecknare. The provider returns the signer to this settings
  page."""

  async def act(deps: Any, body: Any) -> Response:
    origin = await resolve_request_app_origin(request, session=ctx.session)
    started = await collections.start_signature(deps, body, redirect_url=f"{origin}/settings/collections?signed=1", language=_get(body, "language"))
    return collections.connection_response(_get(started, "connection"), {"signUrl": _get(started, "signUrl"), "signers": _get(started, "signers")})

  return await _start_work(request, ctx, collections.signature_body_schema(), "collections.settings.signature", act)


@router.post("/settings/collections/terms", summary="Accept the collections provider's newer terms", response_model=None)
@with_route_context("collections.settings.terms", require_admin=True)
async def collections_terms(request: Request, ctx: RouteContext) -> Response:
  """Accept the provider's terms in the version it presents now, when that is not the version consented to before the
  application. Stores the version, who and when, then tells the provider."""

  async def act(deps: Any, body: Any) -> Response:
    return collections.connection_response(await collections.accept_terms(deps, body))

  return await _start_work(request, ctx, collections.terms_body_schema(), "collections.settings.terms", act)


@router.post("/settings/collections/refresh", summary="Refresh the collections connection's status", response_model=None)
@with_route_context("collections.settings.refresh", require_admin=True)
async def collections_refresh(ctx: RouteContext) -> Response:
  """ "Uppdatera status". Reads the connection at the provider and stores what it says. Starts nothing, so no start
  gate: a company whose start gates have closed still sees where its connection stands."""
  try:
    return collections.connection_response(await collections.refresh_connection(collections.route_service_deps(ctx)))
  except Exception as error:
    return await collections.connection_error_response(error, ctx)


@router.post("/settings/collections/cancel", summary="Cancel the collections activation", response_model=None)
@with_route_context("collections.settings.cancel", require_admin=True)
async def collections_cancel(ctx: RouteContext) -> Response:
  """ "Avbryt aktiveringen", any time before the connection is active. Stopping work is never gated."""
  try:
    return collections.connection_response(await collections.end_connection(collections.route_service_deps(ctx), "cancel"))
  except Exception as error:
    return await collections.connection_error_response(error, ctx)


@router.post("/settings/collections/disconnect", summary="End the collections connection", response_model=None)
@with_route_context("collections.settings.disconnect", require_admin=True)
async def collections_disconnect(ctx: RouteContext) -> Response:
  """ "Avsluta kopplingen". Refused while the company has open cases, unbooked collected payments or unbooked
  settlements (409 COLLECTIONS_DISCONNECT_BLOCKED; the database refuses it too). The agreement with the provider is
  ended outside the app, per its terms."""
  try:
    return collections.connection_response(await collections.end_connection(collections.route_service_deps(ctx), "disconnect"))
  except Exception as error:
    return await collections.connection_error_response(error, ctx)
