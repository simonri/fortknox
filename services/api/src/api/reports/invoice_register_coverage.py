"""Coverage of the invoice register relative to the books, src/lib/reports/invoice-register-coverage.ts (reports.api.13)
over get_invoice_register_coverage. At the pin it replaced src/lib/invoices/invoice-register-coverage.ts, whose earlier
port is api.invoices.register_coverage (invoicing.delta.15 removes or re-homes it).

Stubs (PLAN 4.10): reports owns the port; platform.tests.11's reskontra-population pg test needs it.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# Every source_type the invoice engine (and its correction paths) writes. Owner-value stub (RULINGS 1), needed by
# reconciliation.api.05's reskontra checks; pinned by tests/reconciliation/test_owner_stub_values.py.
INVOICE_ENGINE_SOURCE_TYPES = (
  "invoice_created",
  "invoice_paid",
  "invoice_cash_payment",
  "credit_note",
  "reminder_fee",
  "rot_rut_payout",
  "rot_rut_reclaim",
  "customer_loss",
  "counterparty_setoff",
  "rot_rut_reclassification",
  "storno",
  "correction",
)


async def fetch_invoice_register_coverage(session: AsyncSession, company_id: UUID | str, *, today: str | None = None) -> dict[str, Any]:
  """{covers_from, has_pre_register_invoices}: where the register is complete from, and whether AR debits predate it."""
  raise PortStub("src/lib/reports/invoice-register-coverage.ts:fetchInvoiceRegisterCoverage")


async def has_pre_register_ar_in_period(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> bool:
  """Whether the period holds AR debits from before the register."""
  raise PortStub("src/lib/reports/invoice-register-coverage.ts:hasPreRegisterArInPeriod")
