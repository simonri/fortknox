"""Reading a mailbox into the Inkorg (src/lib/digital-mailboxes/receive.ts): stubs until channels.api.06 lands."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import Logger
from api.common.port_stub import PortStub
from api.documents.arrivals import ArrivalActor


class InboxUnavailableError(Exception):
  """The company has no member to file for. Owner value (RULINGS 1)."""


async def resolve_inbox_owner(session: AsyncSession, connection: dict[str, Any]) -> str | None:
  """resolveInboxOwner: the member who owns what the connection files (who connected it while still a member, else the company's
  owner), or None."""
  raise PortStub("src/lib/digital-mailboxes/receive.ts:resolveInboxOwner")


async def deliver_mailbox_document(
  session: AsyncSession, *, connection: dict[str, Any], receiver: Any, ref: str, owner_id: str, actor: dict[str, str], log: Logger
) -> str:
  """deliverMailboxDocument: fetch one document from the provider and file it in the company's inbox, unless its arrival is recorded
  already. Answers the outcome ('filed', 'already' or 'no_file')."""
  raise PortStub("src/lib/digital-mailboxes/receive.ts:deliverMailboxDocument")


async def sync_connection(session: AsyncSession, *, connection: dict[str, Any], receiver: Any, actor: ArrivalActor, log: Logger) -> dict[str, Any]:
  """syncConnection: file what the mailbox received since `receive_since` and is not recorded yet, at most one run's worth. Answers
  `{filed, already, noFile, failed, more}`; raises InboxUnavailableError."""
  raise PortStub("src/lib/digital-mailboxes/receive.ts:syncConnection")
