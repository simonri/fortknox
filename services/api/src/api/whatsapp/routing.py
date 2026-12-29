"""Which company a conversation is routed to right now, the one a receipt sent this moment would be filed into (port of
src/extensions/general/whatsapp-inbox/lib/routing.ts). Read-only, so the receipt worker and anything else that asks get the same answer.

The ladder: the conversation's pin (live, and the sender still a member), then the link's default company (still a member), then the
sender's only membership. Every membership here means a company that is not archived and a role that takes receipts."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.whatsapp import repository
from api.whatsapp.conversation import has_live_pin
from api.whatsapp.rows import Conversation, PhoneLink

log = create_logger("whatsapp-inbox/routing")


@dataclass(frozen=True, slots=True)
class RoutedCompany:
  company_id: UUID
  # The step of the ladder that answered.
  via: Literal["pin", "default", "single"]


async def is_member(session: AsyncSession, user_id: UUID, company_id: UUID) -> bool:
  return (await repository.find_receipt_membership(session, user_id, str(company_id))).first is not None


async def resolve_routed_company(
  session: AsyncSession, link: PhoneLink, conversation: Conversation | None, now: datetime | None = None
) -> RoutedCompany | Literal["transient_error"] | None:
  """None when the sender has several companies and neither a pin nor a default; 'transient_error' when the membership query failed: a
  database blip must not read as "no memberships"."""
  if conversation and conversation.company_id and has_live_pin(conversation, now) and await is_member(session, link.user_id, conversation.company_id):
    return RoutedCompany(conversation.company_id, "pin")
  if link.default_company_id and await is_member(session, link.user_id, link.default_company_id):
    return RoutedCompany(link.default_company_id, "default")

  companies = await repository.read_receipt_companies(session, link.user_id)
  if companies.error:
    log.warn("membership query failed during company resolution; will retry", {"error": companies.error["message"]})
    return "transient_error"
  return RoutedCompany(companies.rows[0]["id"], "single") if len(companies.rows) == 1 else None
