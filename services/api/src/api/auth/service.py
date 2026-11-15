"""Auth services. Stubs for the parts other modules need before auth.api.02 ports src/lib/auth (PLAN 4.10)."""

from dataclasses import dataclass
from uuid import UUID

from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger


@dataclass(frozen=True, slots=True)
class WritePermissionResult:
  ok: bool
  response: JSONResponse | None = None


async def require_write_permission(session: AsyncSession, user_id: UUID, *, company_id: UUID | None = None, role: str | None = None) -> WritePermissionResult:
  """403 {error: 'Du har endast läsbehörighet i detta företag.'} for a viewer (or no membership) in the active
  company; `company_id`/`role` are facts the caller already established for this request."""
  raise PortStub("src/lib/auth/require-write.ts:requireWritePermission")


async def is_company_admin(session: AsyncSession, company_id: UUID) -> bool:
  """public.user_is_company_admin(company_id) for the session's user; raises when it cannot be evaluated."""
  raise PortStub("src/lib/auth/require-write.ts:isCompanyAdmin")


def company_admin_required_response(log: Logger, request_id: str) -> JSONResponse:
  """The canonical 403 FORBIDDEN for an owner/admin-only action (details.required_roles ['owner', 'admin'])."""
  raise PortStub("src/lib/auth/require-write.ts:companyAdminRequiredResponse")
