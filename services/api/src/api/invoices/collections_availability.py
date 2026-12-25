"""Port of src/lib/collections/availability.ts: what GET /collections/availability answers, everything the UI needs to decide
what to render for collections and delivery, in one read. The UI decides from this alone.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.invoices.collections_catalogue import CatalogueCapabilityEntry, connector_config, get_collections_provider
from api.invoices.collections_connection import connection_facts, load_collection_obligations, load_live_connection
from api.invoices.collections_flags import (
  CollectionsEnv,
  CollectionsGateFacts,
  collections_start_state,
  has_collection_obligations,
  is_pilot_company,
  read_collections_env,
)
from api.invoices.collections_provider_mark import provider_mark_url
from api.invoices.collections_registry import choose_collections_route
from api.onboarding import service as onboarding_service


def build_collections_availability(
  *,
  env: CollectionsEnv,
  facts: CollectionsGateFacts,
  sandbox: bool,
  provider: CatalogueCapabilityEntry | None,
  connect_base_url: str | None = None,
) -> dict[str, Any]:
  """`displayName` is the catalogue's name for the provider, else the one stored on the connection row, else None (the UI then
  says "inkassobolaget"); `markUrl` its square mark, None on the fake route, in a sandbox and without a connector, where the UI
  shows the initials chip. `provider` is None when the catalogue is unreachable, or not read because nothing would show it."""
  connection = facts["connection"]
  route = connection["route"] if connection else "connect"
  profile = provider["provider"] if provider else None
  ref = profile["ref"] if profile else connection.get("providerRef") if connection else None
  return {
    "enabled": env["enabled"],
    "pilot": is_pilot_company(env, facts["companyId"]),
    "capability": facts["capability"],
    "obligations": has_collection_obligations(facts["obligations"]),
    "sandbox": sandbox,
    "start": collections_start_state(facts, env),
    "ladderEnabled": env["ladderEnabled"],
    "deliveryEnabled": env["deliveryEnabled"],
    "connection": {key: connection[key] for key in ("state", "subStatus", "health", "distributionEnabled", "ladderMode", "displayName")}  # type: ignore[literal-required]
    if connection
    else None,
    "provider": {**{key: profile[key] for key in ("displayName", "termsUrl", "feeSummarySv", "portalUrl")}, "features": provider["features"]}
    if provider and profile
    else None,
    "displayName": profile["displayName"] if profile else connection["displayName"] if connection else None,
    "markUrl": None if sandbox or route == "fake" else provider_mark_url(connect_base_url, ref),
  }


async def load_collections_gate_facts(session: AsyncSession, company_id: Any) -> CollectionsGateFacts:
  """The company's collections facts: the paid capability, whether it is a sandbox (which runs on the fake provider without the
  paid capability), the live connection row and the work open at the provider."""
  connection = await load_live_connection(session, company_id)
  return {
    "companyId": str(company_id),
    "capability": await capabilities.has_capability(session, company_id, CAPABILITY.collections),
    "sandbox": await onboarding_service.is_sandbox_company(session, company_id),
    "connection": connection_facts(connection) if connection else None,
    "obligations": await load_collection_obligations(session, company_id),
  }


async def get_collections_availability(
  session: AsyncSession,
  company_id: Any,
  *,
  env: CollectionsEnv | None = None,
  load_facts: Callable[[AsyncSession, Any], Awaitable[CollectionsGateFacts]] = load_collections_gate_facts,
  is_sandbox: Callable[[AsyncSession, Any], Awaitable[bool]] | None = None,
  fetch: Any = None,
) -> dict[str, Any]:
  """The catalogue is read only when something would show the provider: a dark installation makes no Connect call for this page
  at all."""
  env = env if env is not None else read_collections_env()
  loaded = await load_facts(session, company_id)
  sandbox = await (is_sandbox or onboarding_service.is_sandbox_company)(session, company_id)
  facts: CollectionsGateFacts = {**loaded, "sandbox": sandbox}
  connection = facts["connection"]
  shown = collections_start_state(facts, env) != "hidden" or has_collection_obligations(facts["obligations"]) or connection is not None
  route = connection["route"] if connection else choose_collections_route(sandbox=sandbox, fake_adapter_requested=env["fakeAdapterRequested"])
  provider = await get_collections_provider(route, fetch=fetch) if shown else None
  config = None if route == "fake" else connector_config()
  return build_collections_availability(env=env, facts=facts, sandbox=sandbox, provider=provider, connect_base_url=config["baseUrl"] if config else None)
