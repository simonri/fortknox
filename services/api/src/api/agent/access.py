"""Who may use the assistant where: the checks POST /agent/ask, /agent/invoke and /agent/categorize/outcome make themselves.
They resolve the company from the body before the active one, so they stand outside with_route_context."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse

from api.agent import repository
from api.auth.invoicer_role import is_invoicer_role
from api.companies.active_company import get_active_company_id


@dataclass(frozen=True, slots=True)
class AssistantMember:
  company_id: UUID
  role: str


def refused(error: str, status: int, **extra: str) -> JSONResponse:
  return JSONResponse({"error": error, **extra}, status_code=status)


def ai_unconfigured() -> JSONResponse:
  """No AI backend on this installation, distinct from a company without the capability."""
  return refused("Assistenten är inte konfigurerad på den här installationen.", 503, code="ai_unconfigured")


async def assistant_company(session: AsyncSession, user_id: UUID, company_id: str | None) -> UUID | None:
  """The company the request names, else the user's active one."""
  return UUID(company_id) if company_id else await get_active_company_id(session, user_id)


async def assistant_member(session: AsyncSession, user_id: UUID, company_id: UUID) -> AssistantMember | JSONResponse:
  """The caller as a member of the company, or the 403. The invoicing-only role never reaches the assistant, which reads the
  whole company."""
  role = await repository.member_role(session, company_id, user_id)
  if role is None or is_invoicer_role(role):
    return refused("Forbidden", 403)
  return AssistantMember(company_id=company_id, role=role)
