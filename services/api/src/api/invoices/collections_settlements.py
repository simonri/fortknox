"""Payouts of the collections provider booked in the ledger (src/lib/collections/settlements.ts, invoicing.api.19).

Stubs (PLAN 4.10), needed by the payout routes (invoicing.api.15). Answers and rows are mappings with the TypeScript's keys.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

SETTLEMENT_IGNORED_REASON_MAX = 500


async def book_settlement(session: AsyncSession, company_id: Any, settlement_id: str, *, user_id: Any, log: Any = None) -> dict[str, Any]:
  """bookSettlement: `{ok: True, journalEntryId, alreadyBooked, acknowledged}`, or `{ok: False, outcome}` with outcome
  'needs_mapping' (plus `reason` and `issues`), 'not_found', 'not_bookable', 'busy' or 'document_unavailable'."""
  raise PortStub("src/lib/collections/settlements.ts:bookSettlement")


async def resolve_possible_duplicate(
  session: AsyncSession, company_id: Any, settlement_id: str, *, user_id: Any, resolution: str, reason: str | None = None, log: Any = None
) -> dict[str, Any]:
  """resolvePossibleDuplicate: `{ok: True, resolution: 'not_duplicate', booking}` (book_settlement's answer), `{ok: True,
  resolution: 'handled_elsewhere'}`, or `{ok: False, outcome}` with outcome 'not_found', 'not_possible_duplicate', 'busy' or
  'invalid_reason'."""
  raise PortStub("src/lib/collections/settlements.ts:resolvePossibleDuplicate")
