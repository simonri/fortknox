"""The company's momskoder for the reverse-charge basis (src/lib/bookkeeping/chart-vat-treatments.ts).

Stub (PLAN 4.10): bookkeeping.api.14 ports the file. Needed by bookkeeping.delta.14 (test_supplier_bank_match_entry.py),
whose subject reads it for a reverse-charge invoice at f55bc8614.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def fetch_chart_vat_treatments(session: AsyncSession, company_id: UUID | str) -> dict[str, dict[str, Any]]:
  """fetchChartVatTreatments: {default_vat_treatment, default_vat_rate} by account number, for the company's class 4-6
  accounts that carry a momskod (chart_vat_treatments_of over the rows)."""
  raise PortStub("src/lib/bookkeeping/chart-vat-treatments.ts:fetchChartVatTreatments")
