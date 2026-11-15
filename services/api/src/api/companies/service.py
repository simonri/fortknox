"""Company services. Stubs for the parts other modules need before tenancy is ported (PLAN 4.10)."""

from typing import Literal, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def get_active_company_id(session: AsyncSession, user_id: UUID) -> UUID | None:
  """The user's active company (user_preferences.active_company_id, validated against a current membership of a
  non-archived company, else the first such membership), or None."""
  raise PortStub("src/lib/company/context.ts:getActiveCompanyId")


# src/lib/company/entity-type.ts:ENTITY_TYPES (stub: value copied verbatim so request schemas built on it import;
# tenancy replaces it with the real port). The alias is the one spelling; the tuple and lib/api/schemas.ts's
# EntityTypeSchema are derived from it.
type EntityType = Literal["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening"]
ENTITY_TYPES: tuple[EntityType, ...] = get_args(EntityType.__value__)
