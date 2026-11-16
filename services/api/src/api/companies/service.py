"""Company services: the entry points other modules import. Each is ported in its own submodule and re-exported here."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

# First: api.common.invariants (imported below through the entitlements) reads EntityType and
# uses_personnummer_as_org_number from this module while it is still initializing.
from api.companies.entity_type import ENTITY_TYPES, EntityType, uses_personnummer_as_org_number

# isort: split
from api.companies.active_company import CompanyContextError, GatedActiveCompany, get_active_company_id, resolve_active_company_gated
from api.companies.branding import Brand, clear_brand_cache, resolve_brand_for_company, resolve_brand_for_team
from api.companies.branding_config import BrandingConfig, get_branding, register_branding_service
from api.companies.capabilities import CapabilityGrantRow, company_capability_grant_rows, has_capability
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
  "register_branding_service",
  "has_capability",
  "resolve_active_company_gated",
  "resolve_brand_for_company",
  "resolve_brand_for_team",
  "uses_personnummer_as_org_number",
]


async def create_company_for_brand_signup(session: AsyncSession, user_id: UUID, name: str, entity_type: str, brand_id: UUID) -> UUID:
  """The `create_company_for_brand_signup(p_user_id, p_name, p_entity_type, p_brand_id)` RPC, ported to
  api.companies.create_company (imported at call time: that module reaches api.common.invariants, which imports this
  one). Refuses an unknown user or brand (23503) and a user not on the allowlist (42501); returns the id."""
  from api.companies.create_company import create_company_for_brand_signup as create

  return await create(session, user_id, name, entity_type, brand_id)
