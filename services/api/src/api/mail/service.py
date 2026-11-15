"""Mail (channels) services. Stubs for the parts other modules need before channels is ported (PLAN 4.10)."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def end_company_grants(company_id: UUID, user_id: UUID) -> None:
  """getMailSearchService().endCompanyGrants?.(companyId, userId): end an archived company's mailbox grants (each
  revoked at Google unless another company still reads that mailbox, deleted and audited, as a disconnect)."""
  raise PortStub("src/lib/mail-search/service.ts:getMailSearchService.endCompanyGrants")


async def check_email_exists(session: AsyncSession, email: str) -> bool:
  """The `check_email_exists(email_to_check)` RPC (db_objects: channels, python_service): whether an account with
  that email exists."""
  raise PortStub("function:check_email_exists")
