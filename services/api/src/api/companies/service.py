"""Company services. Stubs for the parts other modules need before tenancy is ported (PLAN 4.10)."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def require_company_id(session: AsyncSession, user_id: UUID) -> UUID:
  """The user's active company (user_preferences.active_company_id, else the first non-archived membership);
  raises when there is none."""
  raise PortStub("src/lib/company/context.ts:requireCompanyId")
