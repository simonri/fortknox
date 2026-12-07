"""Collections (inkasso) services. Stubs for the parts other modules need before invoicing ports src/lib/collections
(invoicing.api.15 to .20, PLAN 4.10): the /settings/collections routes (tenancy.api.05) call them.

Each keeps the TS signature and raises PortStub("<ts file>:<export>"). The zod body schemas of activation-form.ts
are reached through accessor functions, so a route validates with them once invoicing replaces the accessor's body
with its schema class.
"""

from typing import Any

from api.common.port_stub import PortStub

_FLAGS = "src/lib/collections/flags.ts"
_FORM = "src/lib/collections/activation-form.ts"
_CONNECTION = "src/lib/collections/connection.ts"
_SERVICE = "src/lib/collections/connection-service.ts"
_ROUTES = "src/lib/collections/settings-routes.ts"


# ── flags.ts, availability.ts, registry.ts, catalogue.ts ───────────────────────────────────────────────────


def read_collections_env() -> Any:
  """flags.ts readCollectionsEnv: the installation's collections flags (kill switch, pilot list, fake adapter)."""
  raise PortStub(f"{_FLAGS}:readCollectionsEnv")


async def get_collections_availability(session: Any, company_id: Any, *, env: Any) -> Any:
  """availability.ts getCollectionsAvailability: {start, sandbox, ...} for the settings page."""
  raise PortStub("src/lib/collections/availability.ts:getCollectionsAvailability")


def choose_collections_route(*, sandbox: bool, fake_adapter_requested: bool) -> Any:
  """registry.ts chooseCollectionsRoute: the provider route a new connection takes."""
  raise PortStub("src/lib/collections/registry.ts:chooseCollectionsRoute")


async def get_collections_provider(route: Any) -> Any:
  """catalogue.ts getCollectionsProvider: the provider's profile and features from the Connect catalogue."""
  raise PortStub("src/lib/collections/catalogue.ts:getCollectionsProvider")


# ── activation-form.ts: the body schemas ─────────────────────────────────────────────────────────────────────


def settings_patch_schema() -> Any:
  """activation-form.ts SettingsPatchSchema."""
  raise PortStub(f"{_FORM}:SettingsPatchSchema")


def consent_body_schema() -> Any:
  """activation-form.ts ConsentBodySchema."""
  raise PortStub(f"{_FORM}:ConsentBodySchema")


def onboarding_body_schema() -> Any:
  """activation-form.ts OnboardingBodySchema."""
  raise PortStub(f"{_FORM}:OnboardingBodySchema")


def signature_body_schema() -> Any:
  """activation-form.ts SignatureBodySchema."""
  raise PortStub(f"{_FORM}:SignatureBodySchema")


def terms_body_schema() -> Any:
  """activation-form.ts TermsBodySchema."""
  raise PortStub(f"{_FORM}:TermsBodySchema")


# ── connection.ts ────────────────────────────────────────────────────────────────────────────────────────────


async def load_live_connection(session: Any, company_id: Any) -> Any:
  """connection.ts loadLiveConnection: the company's live collection_connections row, or None."""
  raise PortStub(f"{_CONNECTION}:loadLiveConnection")


def connection_view(row: Any) -> Any:
  """connection.ts connectionView: the row as the browser sees it, never the provider's handle."""
  raise PortStub(f"{_CONNECTION}:connectionView")


# ── connection-service.ts ────────────────────────────────────────────────────────────────────────────────────


async def load_activation_context(session: Any, company_id: Any) -> Any:
  """connection-service.ts loadActivationContext: the activation form's prefill."""
  raise PortStub(f"{_SERVICE}:loadActivationContext")


async def update_connection_settings(deps: Any, patch: Any) -> Any:
  raise PortStub(f"{_SERVICE}:updateConnectionSettings")


async def end_connection(deps: Any, how: str) -> Any:
  """connection-service.ts endConnection(deps, 'cancel' | 'disconnect')."""
  raise PortStub(f"{_SERVICE}:endConnection")


async def record_consent(deps: Any, body: Any) -> Any:
  raise PortStub(f"{_SERVICE}:recordConsent")


async def submit_onboarding(deps: Any, body: Any) -> Any:
  raise PortStub(f"{_SERVICE}:submitOnboarding")


async def refresh_connection(deps: Any) -> Any:
  raise PortStub(f"{_SERVICE}:refreshConnection")


async def start_signature(deps: Any, body: Any, *, redirect_url: str, language: str) -> Any:
  """connection-service.ts startSignature: {connection, signUrl, signers}."""
  raise PortStub(f"{_SERVICE}:startSignature")


async def accept_terms(deps: Any, body: Any) -> Any:
  raise PortStub(f"{_SERVICE}:acceptTerms")


# ── settings-routes.ts: the routes' shared plumbing ──────────────────────────────────────────────────────────


def route_service_deps(ctx: Any, env: Any = None) -> Any:
  """settings-routes.ts routeServiceDeps: {db, companyId, actor, env} for the connection service."""
  raise PortStub(f"{_ROUTES}:routeServiceDeps")


async def collections_route_gate(ctx: Any, path: str, env: Any) -> Any:
  """settings-routes.ts collectionsRouteGate: the start gate's refusal for a path, or None when it may run."""
  raise PortStub(f"{_ROUTES}:collectionsRouteGate")


def connection_response(row: Any, extra: dict[str, Any] | None = None) -> Any:
  """settings-routes.ts connectionResponse: {data: {connection, ...extra}}, Cache-Control no-store."""
  raise PortStub(f"{_ROUTES}:connectionResponse")


async def connection_error_response(error: BaseException, ctx: Any) -> Any:
  """settings-routes.ts connectionErrorResponse: a validation or collections failure as its envelope; anything else
  is raised again for the wrapper's 500."""
  raise PortStub(f"{_ROUTES}:connectionErrorResponse")
