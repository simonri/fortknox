"""Mail (channels) services: mail search (connected mailboxes), sending domains, email-change claims. Stubs for the
parts other modules need before channels is ported (PLAN 4.10)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class PreparedGrantRevocation:
  """src/lib/mail-search/service.ts PreparedGrantRevocation: the mailbox grants a user connected, read before an
  erasure shreds their tokens; `revoke()` revokes them at the provider (Google) afterwards."""

  revoke: Callable[[], Awaitable[None]]


async def prepare_grant_revocation(user_id: UUID) -> PreparedGrantRevocation | None:
  """getMailSearchService().prepareGrantRevocation(userId): None when the user connected no mailbox (or the mail
  module is disabled)."""
  raise PortStub("src/lib/mail-search/service.ts:prepareGrantRevocation")


# --- Email-change request claims and the profile address mirror (db_objects: channels, python_service). ---


class EmailChangeClaimError(Exception):
  """One of claim_email_change_request's RAISE EXCEPTIONs ("requires an address", "positive window", "authenticated
  user")."""


async def claim_email_change_request(session: AsyncSession, user_id: UUID | None, email: str, window_seconds: int) -> bool:
  """The cross-instance gate in front of an email change (claim_email_change_request RPC, migration
  20260903083000): one INSERT ... ON CONFLICT row lock per user, so exactly one caller per user, address (trimmed,
  lowercased) and window proceeds (True); the rest answer "already pending" (False). A different address always
  wins."""
  raise PortStub("function:claim_email_change_request")


async def release_email_change_request(session: AsyncSession, user_id: UUID | None) -> None:
  """Drop the caller's claim so a retry is clean (release_email_change_request RPC)."""
  raise PortStub("function:release_email_change_request")


async def sync_profile_email(session: AsyncSession, user_id: UUID, email: str | None) -> None:
  """profiles.email follows the account's login address (sync_profile_email, Accounted's trigger on auth.users)."""
  raise PortStub("function:sync_profile_email")


# --- The mail-search service the receipt hunt reads (src/lib/mail-search/service.ts getMailSearchService(), channels).
# The TS service was a registered object with a no-op default (isConfigured() false); these are its methods. Stubs
# (PLAN 4.10), needed by purchasing.api.01 (lib/receipt-hunt/hunt.ts and ingest.ts, behind POST /receipt-hunt/run).


def mail_search_is_configured() -> bool:
  """getMailSearchService().isConfigured(): whether a mail-search provider is registered (the channels extension);
  the default service answers False and the hunt's mail leg is then an empty summary."""
  raise PortStub("src/lib/mail-search/service.ts:getMailSearchService.isConfigured")


async def search_mail(company_id: str, query: dict[str, Any]) -> list[dict[str, Any]]:
  """getMailSearchService().search(companyId, query): search every healthy mailbox connection of the company,
  read-only. `query` {merchant, amount, currency, date, aliases?, useDateWindow?, requireAttachment?, limit?}; each hit
  a MailCandidate {connectionId, mailbox, provider, messageId, subject, from, receivedAt, attachmentIds,
  attachmentNames?, snippet?, bodyText?, bodyIsReceipt}."""
  raise PortStub("src/lib/mail-search/service.ts:getMailSearchService.search")


def mail_search_failure_count() -> int:
  """getMailSearchService().searchFailureCount?.() ?? 0: the connections that refused the most recent search."""
  raise PortStub("src/lib/mail-search/service.ts:getMailSearchService.searchFailureCount")


def release_mail_search_cache() -> None:
  """getMailSearchService().releaseCache?.(): drop the cached messages (they carry their bodies) at the end of a run."""
  raise PortStub("src/lib/mail-search/service.ts:getMailSearchService.releaseCache")


async def fetch_mail_attachment(company_id: str, connection_id: str, message_id: str, attachment_id: str) -> dict[str, Any] | None:
  """getMailSearchService().fetchAttachment(...): one attachment's {filename, mimeType, bytes}, or None."""
  raise PortStub("src/lib/mail-search/service.ts:getMailSearchService.fetchAttachment")
