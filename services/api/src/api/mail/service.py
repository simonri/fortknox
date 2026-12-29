"""Mail (channels) services: mail search (connected mailboxes), sending domains
(api.mail.sending_domains), and the accounts' login addresses with their email-change claims."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.integrations.registry import extension_registry
from api.mail import repository
from api.mail.search_service import GmailSearchService, mail_search_service
from api.mail.sending_domains import claim_sending_domain, remove_sending_domain, update_sending_domain_settings
from api.mail.types import FetchedAttachment, MailCandidate, MailSearchQuery, PreparedGrantRevocation

__all__ = ["PreparedGrantRevocation", "claim_sending_domain", "remove_sending_domain", "update_sending_domain_settings"]


async def check_email_exists(session: AsyncSession, email: str) -> bool:
  """The `check_email_exists(email_to_check)` RPC (db_objects: channels, python_service): whether an account with
  that email exists, whatever the case of either."""
  return await repository.email_exists(session, email)


# --- Email-change request claims and the profile address mirror (db_objects: channels, python_service). ---


class EmailChangeClaimError(Exception):
  """One of claim_email_change_request's RAISE EXCEPTIONs ("requires an address", "positive window", "authenticated
  user")."""


async def claim_email_change_request(session: AsyncSession, user_id: UUID | None, email: str, window_seconds: int) -> bool:
  """The cross-instance gate in front of an email change (claim_email_change_request RPC, migration
  20260903083000): one INSERT ... ON CONFLICT row lock per user, so exactly one caller per user, address (trimmed,
  lowercased) and window proceeds (True); the rest answer "already pending" (False). A different address always
  wins."""
  if user_id is None:
    raise EmailChangeClaimError("claim_email_change_request requires an authenticated user")
  if not email or not email.strip(" "):
    raise EmailChangeClaimError("claim_email_change_request requires an address")
  if window_seconds <= 0:
    raise EmailChangeClaimError("claim_email_change_request requires a positive window")
  return await repository.claim_email_change(session, user_id, email, window_seconds)


async def release_email_change_request(session: AsyncSession, user_id: UUID | None) -> None:
  """Drop the caller's claim so a retry is clean (release_email_change_request RPC)."""
  if user_id is None:
    raise EmailChangeClaimError("release_email_change_request requires an authenticated user")
  await repository.release_email_change(session, user_id)


async def sync_profile_email(session: AsyncSession, user_id: UUID, email: str | None) -> None:
  """profiles.email follows the account's login address (sync_profile_email, Accounted's trigger on auth.users):
  every writer of a changed users.email calls it."""
  await repository.mirror_profile_email(session, user_id, email)


# --- The mail-search seam (port of src/lib/mail-search/service.ts). Accounted's mail extension registered its service here when
# it loaded; without the extension a no-op answered, so the receipt hunt degrades to matching what Underlag already holds.


def _mail_search() -> GmailSearchService | None:
  return mail_search_service if extension_registry.get("mail") is not None else None


def mail_search_is_configured() -> bool:
  """Whether at least one provider has credentials configured."""
  service = _mail_search()
  return service is not None and service.is_configured()


async def search_mail(company_id: str, query: MailSearchQuery) -> list[MailCandidate]:
  """Search every healthy mailbox connection of the company, read-only."""
  service = _mail_search()
  return [] if service is None else await service.search(company_id, query)


def mail_search_failure_count() -> int:
  """The connections that refused the most recent search. A refused mailbox yields no candidates, exactly like an empty one:
  without this a run that Gmail rate-limited would report "found nothing"."""
  service = _mail_search()
  return 0 if service is None else service.search_failure_count()


def release_mail_search_cache() -> None:
  """Drop the messages held for a hunt (they carry their bodies) at the end of a run."""
  if (service := _mail_search()) is not None:
    service.release_cache()


async def fetch_mail_attachment(company_id: str, connection_id: str, message_id: str, attachment_id: str) -> FetchedAttachment | None:
  """Download one attachment through a connection of `company_id`: a connection id can never reach another company's mailbox."""
  service = _mail_search()
  return None if service is None else await service.fetch_attachment(company_id, connection_id, message_id, attachment_id)


async def end_company_grants(company_id: UUID, user_id: UUID) -> None:
  """A company was archived: end every mailbox grant it holds, each exactly as a disconnect by `user_id` would (revoked at the
  provider unless another company still reads that mailbox, row deleted, audited). One failure never stops the rest."""
  if (service := _mail_search()) is not None:
    await service.end_company_grants(company_id, user_id)


async def prepare_grant_revocation(user_id: UUID) -> PreparedGrantRevocation | None:
  """Account erasure: read the grants `user_id` connected, in every company, while their tokens still exist. The caller revokes
  them only after the erasure succeeded; None when there are none."""
  service = _mail_search()
  return None if service is None else await service.prepare_grant_revocation(user_id)
