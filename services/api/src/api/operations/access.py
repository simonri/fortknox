"""Role gates for operations: owner/admin, and the writer gate (port of src/lib/operations/access.ts).

The v1 and MCP doors refuse viewers and nothing more, so an operation that writes what the dashboard reserves for owners and admins
(company settings, bank and payee details, members, keys) calls require_company_admin in its service, before any write and on a dry
run too: an MCP stage is then refused up front, and the approval checks the approving user.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.service import OperationOutcome
from api.operations.types import OperationContext

COMPANY_ADMIN_ROLES: tuple[str, ...] = ("owner", "admin")
"""The roles that manage a company."""


async def require_company_admin(session: AsyncSession, user_id: UUID, company_id: UUID, message_sv: str) -> OperationOutcome | None:
  """requireCompanyAdmin: None for an owner or admin of the company, by the membership read the dashboard's gates use, else the
  FORBIDDEN outcome."""
  from api.auth.service import get_company_role

  result = await get_company_role(session, user_id, company_id=company_id)
  if result.ok and result.role in COMPANY_ADMIN_ROLES:
    return None
  return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=message_sv, details={"required_roles": list(COMPANY_ADMIN_ROLES)})


async def require_company_writer(ctx: OperationContext) -> OperationOutcome | None:
  """requireCompanyWriter: None when the caller keeps the company's books, else the read-only refusal. For an operation that writes
  what the caller could not write themselves: every door checks the role before run() too, but this must not rest on that alone."""
  from api.auth.invoicer_role import is_bookkeeping_writer_role
  from api.auth.service import get_company_role, read_only_refusal

  result = await get_company_role(ctx.session, ctx.user_id, company_id=ctx.company_id)
  if result.ok and is_bookkeeping_writer_role(result.role):
    return None
  return OperationOutcome(ok=False, code="FORBIDDEN", **read_only_refusal("ROLE_READ_ONLY"))
