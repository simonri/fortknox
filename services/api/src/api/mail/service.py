"""Mail (channels) services. Stubs for the parts other modules need before channels is ported (PLAN 4.10)."""

from typing import Any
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


async def update_sending_domain_settings(session: AsyncSession, company_id: UUID, user_id: UUID, patch: dict[str, Any]) -> Any:
  """updateSendingDomainSettings: change the sender presentation (sender_local_part, sender_name, enabled) of the
  company's sending domain. Only an owner or admin of the company may (the company_sending_domains_update policy);
  a plain member changes nothing."""
  raise PortStub("src/extensions/general/email/lib/sending-domains.ts:updateSendingDomainSettings")


async def claim_sending_domain(session: AsyncSession, company_id: UUID, user_id: UUID, raw_domain: str) -> Any:
  """claimSendingDomain: register a pending sending domain for the company. Only an owner or admin may (the
  company_sending_domains_insert policy); anyone else inserts nothing."""
  raise PortStub("src/extensions/general/email/lib/sending-domains.ts:claimSendingDomain")


async def remove_sending_domain(session: AsyncSession, company_id: UUID, user_id: UUID) -> Any:
  """removeSendingDomain: delete the company's sending domain. Only an owner or admin may (the
  company_sending_domains_delete policy)."""
  raise PortStub("src/extensions/general/email/lib/sending-domains.ts:removeSendingDomain")
