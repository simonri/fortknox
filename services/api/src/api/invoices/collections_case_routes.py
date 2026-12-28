"""What the invoice collection routes share (port of src/lib/collections/case-routes.ts, early, for invoicing.api.16): the services'
dependencies for a person in the dashboard, and the answer to a refusal."""

from typing import Any

from starlette.responses import Response

from api.common.errors import UNDEFINED, error_response_from_code
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext
from api.common.zod import js_trim
from api.companies.capabilities import capability_blocked_response
from api.companies.entitlement_keys import CAPABILITY
from api.invoices.collections_availability import load_collections_gate_facts
from api.invoices.collections_connection import load_live_connection
from api.invoices.collections_errors import collections_error_message, provider_display_name
from api.invoices.collections_flags import CollectionsEnv
from api.invoices.collections_responses import collections_error_response
from api.invoices.collections_rows import read_row
from api.invoices.collections_service_deps import CollectionsActor, CollectionsRefusal, CollectionsServiceDeps, has_collections_wording


async def route_actor_name(ctx: RouteContext) -> str:
  """settings-routes.ts routeActor's name: the profile's (Accounted read the auth user's metadata), else the e-mail."""
  profile = await read_row(ctx.session, "SELECT full_name FROM profiles WHERE id = CAST(:u AS uuid)", u=str(ctx.user.id))
  name = js_trim((profile["full_name"] if profile else None) or "")
  return name or ctx.user.email or str(ctx.user.id)


async def web_case_service_deps(ctx: RouteContext, env: CollectionsEnv) -> CollectionsServiceDeps:
  """The case services' dependencies for a person in the web UI: attestations are theirs to give."""
  return CollectionsServiceDeps(
    session=ctx.session,
    company_id=str(ctx.company_id),
    actor=CollectionsActor(user_id=str(ctx.user.id), name=await route_actor_name(ctx)),
    channel="web",
    facts=await load_collections_gate_facts(ctx.session, ctx.company_id),
    env=env,
    log=ctx.log,
  )


async def case_refusal_response(refusal: CollectionsRefusal, ctx: RouteContext) -> Response:
  """The answer to a refusal: the paywall for a missing capability, the provider's own failure worded with its name, collections
  codes with the name filled in, and the registry's sentence for anything else."""
  code: str = refusal["code"]
  if code == "CAPABILITY_REQUIRED":
    return capability_blocked_response(CAPABILITY.collections)
  worded = refusal.get("upstream") is not None or has_collections_wording(code)
  provider: str | None = None
  if worded:
    # The connection row's name (the catalogue's at activation), else the neutral word.
    connection = await load_live_connection(ctx.session, ctx.company_id)
    provider = provider_display_name(connection_name=connection["display_name"] if connection else None)
  if refusal.get("upstream") is not None:
    return collections_error_response(refusal["upstream"], ctx.log, provider=provider, request_id=ctx.request_id)
  details: Any = to_js_value(refusal["details"]) if "details" in refusal else UNDEFINED
  return error_response_from_code(
    code,
    ctx.log,
    request_id=ctx.request_id,
    status=refusal["status"],
    message_sv=collections_error_message(code, provider=provider, locale="sv") if worded else None,
    message_en=collections_error_message(code, provider=provider, locale="en") if worded else None,
    details=details,
  )
