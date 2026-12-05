"""The live reskontra reports (ports of src/lib/reports/ar-ledger.ts, reports.api.02, and supplier-ledger.ts,
reports.api.07).

Stubs (PLAN 4.10): reports owns the ports; the past-due doors test (platform.delta.03) needs them.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def generate_ar_ledger(session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None, *, strict: bool = False) -> Any:
  """Kundreskontra: each customer's open invoices aged from the Swedish day."""
  raise PortStub("src/lib/reports/ar-ledger.ts:generateARLedger")


async def generate_supplier_ledger(
  session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None, *, strict: bool = False, include_invoices: bool = False
) -> Any:
  """Leverantörsreskontra: each supplier's open invoices aged from the Swedish day."""
  raise PortStub("src/lib/reports/supplier-ledger.ts:generateSupplierLedger")
