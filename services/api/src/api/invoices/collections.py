"""Collections (inkasso) services, as the /settings/collections routes (tenancy.api.05) and the collections routes call them, and
their shared plumbing (port of src/lib/collections/settings-routes.ts): the gate, the service's dependencies, and the answers. The
body schemas (collections_activation_form) are reached through accessor functions.
"""

from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response

from api.common.js_json import to_js_value
from api.common.route_context import RouteContext
from api.invoices import collections_activation_form as activation_form
from api.invoices import collections_connection_service as connection_service
from api.invoices.collections_availability import get_collections_availability as get_collections_availability
from api.invoices.collections_availability import load_collections_gate_facts
from api.invoices.collections_case_routes import route_actor_name
from api.invoices.collections_catalogue import get_collections_provider as get_collections_provider
from api.invoices.collections_connection import connection_view as connection_view
from api.invoices.collections_connection import load_live_connection as load_live_connection
from api.invoices.collections_connection_service import accept_terms as accept_terms
from api.invoices.collections_connection_service import activation_view
from api.invoices.collections_connection_service import end_connection as end_connection
from api.invoices.collections_connection_service import record_consent as record_consent
from api.invoices.collections_connection_service import refresh_connection as refresh_connection
from api.invoices.collections_connection_service import start_signature as start_signature
from api.invoices.collections_connection_service import submit_onboarding as submit_onboarding
from api.invoices.collections_connection_service import update_connection_settings as update_connection_settings
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_flags import CollectionsEnv, CollectionsPath, collections_gate
from api.invoices.collections_flags import read_collections_env as read_collections_env
from api.invoices.collections_registry import choose_collections_route as choose_collections_route
from api.invoices.collections_responses import collections_error_response, collections_gate_response

# ── activation-form.ts: the body schemas ─────────────────────────────────────────────────────────────────────


def settings_patch_schema() -> type[activation_form.SettingsPatchSchema]:
  return activation_form.SettingsPatchSchema


def consent_body_schema() -> type[activation_form.ConsentBodySchema]:
  return activation_form.ConsentBodySchema


def onboarding_body_schema() -> type[activation_form.OnboardingBodySchema]:
  return activation_form.OnboardingBodySchema


def signature_body_schema() -> type[activation_form.SignatureBodySchema]:
  return activation_form.SignatureBodySchema


def terms_body_schema() -> type[activation_form.TermsBodySchema]:
  return activation_form.TermsBodySchema


# ── connection-service.ts ────────────────────────────────────────────────────────────────────────────────────


async def load_activation_context(session: AsyncSession, company_id: Any) -> dict[str, Any]:
  """The activation form's prefill as the settings page reads it."""
  return activation_view(await connection_service.load_activation_context(session, company_id))


# ── settings-routes.ts: the routes' shared plumbing ──────────────────────────────────────────────────────────


async def route_service_deps(ctx: RouteContext, env: CollectionsEnv | None = None) -> connection_service.ConnectionServiceDeps:
  """The connection service's dependencies for the person behind the request."""
  actor = connection_service.ConnectionActor(user_id=str(ctx.user.id), name=await route_actor_name(ctx), email=ctx.user.email or None)
  return connection_service.ConnectionServiceDeps(session=ctx.session, company_id=str(ctx.company_id), actor=actor, env=env or read_collections_env())


async def collections_route_gate(ctx: RouteContext, path: CollectionsPath, env: CollectionsEnv) -> Response | None:
  """The start gate's refusal for a path, or None when it may run."""
  decision = collections_gate(path, await load_collections_gate_facts(ctx.session, ctx.company_id), env)
  return None if decision["allowed"] else collections_gate_response(decision["code"], decision["status"], ctx.log, ctx.request_id)


def connection_response(row: Mapping[str, Any] | None, extra: Mapping[str, Any] | None = None) -> Response:
  """`{data: {connection}}`: the view, never the provider's handle."""
  data = {"connection": connection_view(row) if row else None, **(extra or {})}
  return JSONResponse(to_js_value({"data": data}), headers={"Cache-Control": "no-store"})


async def connection_error_response(error: Exception, ctx: RouteContext) -> Response:
  """The answer to a failed connection action: field errors as a validation envelope (keys the browser words), a collections or
  provider failure with the provider's name filled in. Anything else is raised again for the route wrapper's 500."""
  if isinstance(error, connection_service.ActivationValidationError):
    errors = [{"field": name, "message": message, "code": "custom"} for name, message in error.errors.items()]
    return JSONResponse({"error": "Validation failed", "type": "validation_error", "errors": errors}, status_code=400)
  if not isinstance(error, CollectionsError):
    raise error
  provider: str | None = None
  with suppress(Exception):
    connection = await load_live_connection(ctx.session, ctx.company_id)
    provider = connection["display_name"] if connection else None
  return collections_error_response(error, ctx.log, provider=provider, request_id=ctx.request_id)
