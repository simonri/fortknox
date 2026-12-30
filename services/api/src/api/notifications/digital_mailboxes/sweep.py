"""The sweep of every connected mailbox (src/lib/digital-mailboxes/sweep.ts): a stub until channels.api.06 lands."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import Logger
from api.common.port_stub import PortStub


async def sweep_digital_mailboxes(session: AsyncSession, *, log: Logger) -> dict[str, Any]:
  """sweepDigitalMailboxes: `{connections, activated, filed, failed, deferred, errors: [{companyId, provider, reason}]}`."""
  raise PortStub("src/lib/digital-mailboxes/sweep.ts:sweepDigitalMailboxes")
