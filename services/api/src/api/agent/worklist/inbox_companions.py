"""The open inbox items that wait for nobody (port of src/lib/worklist/inbox-companions.ts)."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.inbox_pairings import read_inbox_pairings
from api.agent.worklist.categories import CompanionIds


def inbox_companion_ids(session: AsyncSession, company_id: UUID | str) -> CompanionIds:
  """inboxCompanionIds: of the given open items, a receipt that came with its invoice as one purchase, and an open half whose other half
  is booked already. The Att göra inbox count leaves them out, as the Inkorg's Behöver dig does. Raises on a failed read."""

  async def companions(rows: Sequence[Mapping[str, Any]]) -> frozenset[str]:
    pairings = await read_inbox_pairings(session, company_id, rows, read_deliveries=True)
    return frozenset(item_id for item_id, pairing in pairings.items() if pairing["role"] in ("receipt", "booked_companion"))

  return companions
