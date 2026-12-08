"""The open customer invoices as the bank side asks for them (src/lib/invoices/bank-open-invoices.ts).

Typed stub (RULINGS 1), needed by platform.api.09 (api.common.composition.open_invoices); invoicing.api.21 ports it.
"""

from api.common.port_stub import port_stub_callable
from api.transactions.open_invoices import OpenInvoices

_SOURCE = "src/lib/invoices/bank-open-invoices.ts:bankOpenInvoices"

BANK_OPEN_INVOICES = OpenInvoices(
  load_customer_invoice_pool=port_stub_callable(_SOURCE),
  suggest_split_parts=port_stub_callable(_SOURCE),
  find_categorize_interception=port_stub_callable(_SOURCE),
)
