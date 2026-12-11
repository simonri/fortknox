"""The KPI reads of src/lib/reports/kpi.ts (reports.api.06) over get_paid_invoice_days and get_kpi_supplier_invoices.

Stubs (PLAN 4.10): reports owns the ports; platform.tests.11's reskontra-population pg test needs them.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def fetch_payment_days_in_range(session: AsyncSession, company_id: UUID | str, from_date: str, to_date: str) -> dict[str, Any]:
  """{invoiceCount, totalDays} of the customer invoices paid in the range."""
  raise PortStub("src/lib/reports/kpi.ts:fetchPaymentDaysInRange")


async def fetch_top_supplier_invoices(session: AsyncSession, company_id: UUID | str, period_start: str, period_end: str) -> dict[str, Any]:
  """{data, error}: the period's supplier invoices in id order, credited ones left out."""
  raise PortStub("src/lib/reports/kpi.ts:fetchTopSupplierInvoices")


def aggregate_top_suppliers(rows: list[dict[str, Any]]) -> dict[str, Any]:
  """{suppliers, unconvertedFxCount}: the invoices summed per supplier in SEK."""
  raise PortStub("src/lib/reports/kpi.ts:aggregateTopSuppliers")
