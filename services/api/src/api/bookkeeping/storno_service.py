"""Storno and rättelse (src/lib/core/bookkeeping/storno-service.ts, bookkeeping.api.11). Stubs (PLAN 4.10) for the
correct and recordate routes bookkeeping.api.02 ported: the owner chunk replaces them with the real port.

Both post a storno of a posted verifikat and a corrected (rättelse) entry through the engine, relink the original's
bank transactions and documents to the correction, and raise the typed bookkeeping errors (CannotCorrectNonPosted,
JournalEntryNotBalanced, MeaninglessCorrection, CorrectionChainTooDeep, NoOpenPeriodForDate, TargetPeriodClosed /
TargetPeriodLocked, ...) that the routes map through bookkeeping_error_response.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def correct_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  original_entry_id: str,
  corrected_lines: list[dict[str, Any]],
  *,
  description: str | None = None,
  allow_deep_chain: bool | None = None,
) -> dict[str, Any]:
  """correctEntry: storno the original and post the corrected lines as a rättelse (correction_of_id = original).
  Returns {reversal, corrected, transactionRelinkError?, documentRelinkError?}."""
  raise PortStub("src/lib/core/bookkeeping/storno-service.ts:correctEntry")


async def recordate_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str, new_entry_date: str, *, allow_deep_chain: bool | None = None
) -> dict[str, Any]:
  """recordateEntry: move a posted verifikat to another date (and period) by storno + re-post of its lines. Returns
  {reversal, corrected}."""
  raise PortStub("src/lib/core/bookkeeping/storno-service.ts:recordateEntry")
