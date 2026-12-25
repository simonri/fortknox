"""The live reskontra reports: kundreskontra (ar_ledger) and leverantörsreskontra (src/lib/reports/supplier-ledger.ts,
reports.api.07; a stub, PLAN 4.10, needed by the past-due doors test of platform.delta.03)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.reports.ar_ledger import generate_ar_ledger

__all__ = ["generate_ar_ledger", "generate_supplier_ledger"]


async def generate_supplier_ledger(
  session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None, *, strict: bool = False, include_invoices: bool = False
) -> Any:
  """Leverantörsreskontra: each supplier's open invoices aged from the Swedish day."""
  raise PortStub("src/lib/reports/supplier-ledger.ts:generateSupplierLedger")
