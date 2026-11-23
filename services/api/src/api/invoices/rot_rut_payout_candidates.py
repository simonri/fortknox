"""Open, unsettled ROT/RUT begäran for a company: the candidate pool for matching Skatteverkets utbetalning against a
bank row (port of src/lib/invoices/rot-rut-payout-candidates.ts).

Own module so import-time callers (bank ingest, the batch re-suggest route) can be tested with the pool replaced.
Non-fatal: any error yields an empty pool and matching is skipped.
"""

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.invoices.rot_rut_payout_matching import OPEN_ROT_RUT_PAYOUT_STATUSES

_OPEN_REQUESTS = """
  SELECT id, name, deduction_type, status, requested_total, decided_total, settlement_journal_entry_id
    FROM rot_rut_payout_requests
   WHERE company_id = CAST(:c AS uuid) AND status = ANY(CAST(:statuses AS text[])) AND settlement_journal_entry_id IS NULL
"""


async def load_open_rot_rut_payout_requests(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  """The company's open begäran without a settlement voucher, as {id, name, deduction_type, status, requested_total,
  decided_total, settlement_journal_entry_id}; [] on any error."""
  try:
    async with session.begin_nested():
      rows = (await session.execute(text(_OPEN_REQUESTS), {"c": str(company_id), "statuses": list(OPEN_ROT_RUT_PAYOUT_STATUSES)})).mappings().all()
  except Exception:
    return []
  return [pg_row(row) for row in rows]
