"""What the dashboard's /bolaget routes share (port of src/lib/bolaget/session.ts): the operation context from a route
context, the gate as a response, the company line of the PDFs, and who may see a full personnummer (an owner or admin,
ABL 5:5 printout)."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.agent.service import COMPANY_ADMIN_ROLES
from api.auth.service import get_company_role
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext
from api.common.zod import js_trim
from api.companies.org_number import read_company_org_number
from api.corporate import repository
from api.corporate.gate import BolagetScope, bolaget_gate
from api.corporate.pdf_data import PdfCompany


def operation_context(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


async def bolaget_gate_response(ctx: RouteContext, scope: BolagetScope = "all") -> Response | None:
  """The gate's refusal as a response, or None when the company may use the registers."""
  code = await bolaget_gate(ctx.session, ctx.company_id, scope)
  return error_response_from_code(code, ctx.log, request_id=ctx.request_id) if code else None


async def company_for_pdf(session: AsyncSession, company_id: UUID) -> PdfCompany:
  name = await repository.company_name(session, company_id)
  return {"name": js_trim(name or "") or "Bolaget", "org_number": await read_company_org_number(session, company_id)}


async def caller_is_company_admin(session: AsyncSession, user_id: UUID, company_id: UUID, role: str | None = None) -> bool:
  """Whether the caller is an owner or admin: they print the aktiebok with full personnummer. A `role` the request
  already knows skips the read."""
  result = await get_company_role(session, user_id, company_id=company_id, role=role)
  return result.ok and result.role in COMPANY_ADMIN_ROLES
