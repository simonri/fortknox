"""Company services: the entry points other modules import. Ported parts live in their own submodules and are
re-exported here; the rest are stubs until their tenancy chunk lands (PLAN 4.10)."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# First: api.common.invariants (imported below through the entitlements) reads EntityType and
# uses_personnummer_as_org_number from this module while it is still initializing.
from api.companies.entity_type import ENTITY_TYPES, EntityType, uses_personnummer_as_org_number
# isort: split
from api.companies.active_company import CompanyContextError, GatedActiveCompany, get_active_company_id, resolve_active_company_gated
from api.companies.branding import Brand, clear_brand_cache, resolve_brand_for_company, resolve_brand_for_team
from api.companies.entitlements import MultiUserState, company_multi_user_ok, company_multi_user_state

__all__ = [
  "ENTITY_TYPES",
  "Brand",
  "BrandingConfig",
  "CapabilityGrantRow",
  "CompanyContextError",
  "EntityType",
  "GatedActiveCompany",
  "MultiUserState",
  "clear_brand_cache",
  "company_capability_grant_rows",
  "company_multi_user_ok",
  "company_multi_user_state",
  "create_company_for_brand_signup",
  "get_active_company_id",
  "get_branding",
  "has_capability",
  "resolve_active_company_gated",
  "resolve_brand_for_company",
  "resolve_brand_for_team",
  "uses_personnummer_as_org_number",
]


@dataclass(frozen=True, slots=True)
class BrandingConfig:
  """src/lib/branding/service.ts BrandingConfig: the platform's white-label values (defaults < env < override)."""

  app_name: str
  app_description: str
  legal_entity: str
  support_email: str
  privacy_email: str
  security_email: str
  auth_email_from: str
  app_url: str
  logo_path: str
  favicon_path: str
  apple_touch_icon_path: str
  pwa_icon_base_path: str
  theme_color: str
  manifest_theme_color: str
  manifest_background_color: str
  hidden_nav_hrefs: list[str] = field(default_factory=list)
  nav_density: Literal["standard", "slim"] = "standard"


def get_branding() -> BrandingConfig:
  """The platform branding (app name, support addresses, app URL, ...), read at call time."""
  raise PortStub("src/lib/branding/service.ts:getBranding")


async def has_capability(session: AsyncSession, company_id: UUID | str, capability: str) -> bool:
  """Whether the company currently holds an entitlement capability (src/lib/entitlements/keys.ts CAPABILITY)."""
  raise PortStub("src/lib/entitlements/has-capability.ts:hasCapability")


@dataclass(frozen=True, slots=True)
class CapabilityGrantRow:
  capability_key: str
  expires_at: datetime | None
  source: str
  team_id: UUID | None


async def company_capability_grant_rows(
  session: AsyncSession, company_id: UUID, capability_keys: list[str], connector_only: bool = False
) -> list[CapabilityGrantRow]:
  """The `company_capability_grant_rows(p_company_id, p_capability_keys, p_connector_only)` RPC (db_objects: tenancy,
  python_service; SECURITY DEFINER, migration 20260925081321): the company's own and its byrå team's grant rows for
  the keys (expired ones included; only source 'connector' when connector_only), readable by a company member who is
  not on the team. A signed-in non-member is refused with sqlstate 42501 ('unauthorized')."""
  raise PortStub("function:company_capability_grant_rows")


async def create_company_for_brand_signup(session: AsyncSession, user_id: UUID, name: str, entity_type: str, brand_id: UUID) -> UUID:
  """The `create_company_for_brand_signup(p_user_id, p_name, p_entity_type, p_brand_id)` RPC (db_objects: tenancy,
  python_service), called by the server only (src/lib/company/actions.ts): creates the company on the brand's byrå
  team for a user whose lowercased email is on the brand's signup allowlist, with the user as owner (team sync adds
  the byrå). Refuses an unknown user or brand (23503) and a user not on the allowlist (42501); returns the id."""
  raise PortStub("function:create_company_for_brand_signup")


