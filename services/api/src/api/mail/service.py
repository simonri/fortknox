"""Mail search (connected mailboxes). Stubs for the parts other modules need before channels lands (PLAN 4.10)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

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
