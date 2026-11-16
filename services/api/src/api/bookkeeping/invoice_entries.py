"""Customer-invoice verifikat (lib/bookkeeping/invoice-entries.ts). bookkeeping.api.06 ports it; the function the
fix-cash-mismatch route calls is a typed stub until then (DECISIONS 2026-11-16, bookkeeping.api.01)."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def create_invoice_payment_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: dict[str, Any],
  payment_date: str,
  exchange_rate_difference: Any = None,
  counterparty_name: str | None = None,
  amount: Decimal | None = None,
) -> dict[str, Any] | None:
  """createInvoicePaymentJournalEntry: the payment verifikat clearing the invoice's 1510 receivable (Dr bank / Cr
  1510, with FX difference lines for a foreign-currency invoice). None when nothing is to be booked."""
  raise PortStub("src/lib/bookkeeping/invoice-entries.ts:createInvoicePaymentJournalEntry")
