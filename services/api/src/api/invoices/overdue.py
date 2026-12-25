"""When a customer invoice is overdue (port of src/lib/invoices/overdue.ts, invoicing.api.25).

Stub (PLAN 4.10) but for OVERDUE_INVOICE_SQL: invoicing owns the port; the past-due doors test (platform.delta.03) needs it.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub

OVERDUE_INVOICE_SQL = """status IN ('sent', 'overdue', 'partially_paid') AND document_type = 'invoice'
  AND credited_invoice_id IS NULL AND total >= 0 AND remaining_amount > 0 AND due_date < CAST(CAST(:today AS text) AS date)"""
"""filterOverdueInvoices as a WHERE clause on `invoices`: owed, a real faktura, not a credit note, an open remainder, past
its due date on `:today`. The real rule, ahead of invoicing's port (RULINGS ruling 1; tax.web.01's Viktiga datum)."""


def is_invoice_overdue(invoice: Mapping[str, Any], today: str | None = None) -> bool:
  """Owed and past its due date (the day after the due date is the first overdue day); `today` defaults to the
  Swedish day."""
  raise PortStub("src/lib/invoices/overdue.ts:isInvoiceOverdue")
