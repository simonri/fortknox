"""Collections (inkasso) services, as the /settings/collections routes (tenancy.api.05) and the collections routes call them.
Stubs for settings-routes.ts, which invoicing.api.19 ports (PLAN 4.10).

Each stub keeps the TS signature and raises PortStub("<ts file>:<export>"). The zod body schemas (collections_activation_form) are
reached through accessor functions.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.common.port_stub import PortStub
from api.common.route_context import RouteContext
from api.invoices import collections_activation_form as activation_form
from api.invoices import collections_connection_service as connection_service
from api.invoices.collections_availability import get_collections_availability as get_collections_availability
from api.invoices.collections_availability import load_collections_gate_facts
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
from api.invoices.collections_flags import CollectionsEnv, CollectionsPath, collections_gate
from api.invoices.collections_flags import read_collections_env as read_collections_env
from api.invoices.collections_registry import choose_collections_route as choose_collections_route
from api.invoices.collections_responses import collections_gate_response

_ROUTES = "src/lib/collections/settings-routes.ts"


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


def route_service_deps(ctx: Any, env: Any = None) -> Any:
  """settings-routes.ts routeServiceDeps: {db, companyId, actor, env} for the connection service."""
  raise PortStub(f"{_ROUTES}:routeServiceDeps")


async def collections_route_gate(ctx: RouteContext, path: CollectionsPath, env: CollectionsEnv) -> Response | None:
  """settings-routes.ts collectionsRouteGate: the start gate's refusal for a path, or None when it may run."""
  decision = collections_gate(path, await load_collections_gate_facts(ctx.session, ctx.company_id), env)
  return None if decision["allowed"] else collections_gate_response(decision["code"], decision["status"], ctx.log, ctx.request_id)


def connection_response(row: Any, extra: dict[str, Any] | None = None) -> Any:
  """settings-routes.ts connectionResponse: {data: {connection, ...extra}}, Cache-Control no-store."""
  raise PortStub(f"{_ROUTES}:connectionResponse")


async def connection_error_response(error: BaseException, ctx: Any) -> Any:
  """settings-routes.ts connectionErrorResponse: a validation or collections failure as its envelope; anything else
  is raised again for the wrapper's 500."""
  raise PortStub(f"{_ROUTES}:connectionErrorResponse")
