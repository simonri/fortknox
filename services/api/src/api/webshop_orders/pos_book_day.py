"""Booking one POS sales day (src/lib/pos-sales/book-day.ts).

Stub (PLAN 4.10): webshops.api.06 ports the file. Needed by platform.tests.10
(tests/integrity/test_pg_posting_parity_blocks.py, the kassa flows).
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def book_pos_sales_day(session: AsyncSession, company_id: Any, user_id: Any, input_: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
  """bookPosSalesDay: `{ok: True, dryRun, data: {journal_entry_id, ...}}` or `{ok: False, code, details}`."""
  raise PortStub("src/lib/pos-sales/book-day.ts:bookPosSalesDay")
