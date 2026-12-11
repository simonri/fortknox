"""When a customer invoice is overdue (port of src/lib/invoices/overdue.ts, invoicing.api.25).

Stub (PLAN 4.10): invoicing owns the port; the past-due doors test (platform.delta.03) needs it.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


def is_invoice_overdue(invoice: Mapping[str, Any], today: str | None = None) -> bool:
  """Owed and past its due date (the day after the due date is the first overdue day); `today` defaults to the
  Swedish day."""
  raise PortStub("src/lib/invoices/overdue.ts:isInvoiceOverdue")
