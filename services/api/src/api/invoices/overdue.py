"""When a customer invoice is overdue (port of src/lib/invoices/overdue.ts, invoicing.api.25).

Stub (PLAN 4.10): invoicing owns the port; the past-due doors test (platform.delta.03) needs it.
"""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.credit_note_state import EXCLUDE_CREDIT_NOTES_SQL
from api.common.port_stub import PortStub
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES

_OWED_STATUSES = ", ".join(f"'{status}'" for status in OWED_INVOICE_STATUSES)

# filterOwedInvoices: the receivables of an unaliased `invoices` query (ported early by invoicing.delta.08).
OWED_INVOICES_SQL = f"status IN ({_OWED_STATUSES}) AND document_type = 'invoice' AND {EXCLUDE_CREDIT_NOTES_SQL} AND remaining_amount > 0"


def is_invoice_overdue(invoice: Mapping[str, Any], today: str | None = None) -> bool:
  """Owed and past its due date (the day after the due date is the first overdue day); `today` defaults to the
  Swedish day."""
  raise PortStub("src/lib/invoices/overdue.ts:isInvoiceOverdue")
