"""The customer invoice ingest pass (src/lib/invoices/customer-invoice-ingest-matcher.ts).

Typed stub (RULINGS 1): the pass's metadata at f55bc8614, its functions PortStubs. Needed by platform.api.09
(api.common.composition.ingest_matchers); invoicing.api.23 ports the file.
"""

from api.common.port_stub import port_stub_callable
from api.transactions.ingest_matcher import IngestMatcher

_SOURCE = "src/lib/invoices/customer-invoice-ingest-matcher.ts:customerInvoiceIngestMatcher"

CUSTOMER_INVOICE_INGEST_MATCHER = IngestMatcher(
  id="customer-invoice",
  order=300,
  module="invoicing",
  direction="income",
  on_reread=True,
  prepare=port_stub_callable(_SOURCE),
  match=port_stub_callable(_SOURCE),
)
