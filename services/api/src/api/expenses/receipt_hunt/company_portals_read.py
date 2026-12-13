"""The company's own portals (src/lib/receipt-hunt/company-portals-read.ts, purchasing.api.08).

Stub (PLAN 4.10): purchasing.api.08 ports the read; documents.api.06 needs it for load_expectations
(api.documents.expectations_read), which reads the portals once beside the history.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.expenses.receipt_hunt.company_portals import CompanyPortal


async def read_company_portals(session: AsyncSession, company_id: Any) -> list[CompanyPortal]:
  """readCompanyPortals: every company_portals row of the company (id, counterparty_key, vendor_name, url), in id order;
  [] when the read fails (directory only)."""
  raise PortStub("src/lib/receipt-hunt/company-portals-read.ts:readCompanyPortals")
