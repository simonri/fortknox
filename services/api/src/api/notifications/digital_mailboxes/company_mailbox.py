"""Whether a company has a mailbox at Kivra (src/lib/digital-mailboxes/company-mailbox.ts): a stub until its part of
channels.api.05 lands."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

type CompanyMailboxMatch = Literal["has", "none", "unknown"]


async def kivra_company_mailbox_for_company(session: AsyncSession, company_id: UUID, connection: dict[str, Any] | None) -> CompanyMailboxMatch | None:
  """kivraCompanyMailboxForCompany: None while the question is moot (`connection`, the company's Kivra summary, already receives, or
  the company cannot receive from Kivra)."""
  raise PortStub("src/lib/digital-mailboxes/company-mailbox.ts:kivraCompanyMailboxForCompany")
