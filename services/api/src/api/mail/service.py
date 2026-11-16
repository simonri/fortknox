"""Mail search (connected mailboxes). Stubs for the parts other modules need before channels lands (PLAN 4.10)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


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
