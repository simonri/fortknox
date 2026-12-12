"""Match on arrival: the bank row an inbox item looks already paid by (src/lib/documents/inbox-bank-match.ts,
documents.api.04).

Stub for documents.delta.02 (getInboxItem's bank_match, stubs/documents.csv). getInboxItem catches a failed read and
answers no proposal, as the TS did for any failure: the proposal is a hint, never the item itself.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def read_inbox_bank_match(session: AsyncSession, company_id: Any, item: dict[str, Any]) -> dict[str, Any] | None:
  """The proposal to show for an item, or None. Raises on a failed read."""
  raise PortStub("src/lib/documents/inbox-bank-match.ts:readInboxBankMatch")
