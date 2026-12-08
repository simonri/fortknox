"""The supplier invoice ingest pass (src/lib/invoices/supplier-invoice-ingest-matcher.ts).

Typed stub (RULINGS 1): the pass's metadata at f55bc8614, its match a PortStub. Needed by platform.api.09
(api.common.composition.ingest_matchers); invoicing.api.27 ports the file.
"""

from api.common.port_stub import port_stub_callable
from api.transactions.ingest_matcher import IngestMatcher

SUPPLIER_INVOICE_INGEST_MATCHER = IngestMatcher(
  id="supplier-invoice",
  order=320,
  module="supplier-invoices",
  direction="expense",
  on_reread=True,
  match=port_stub_callable("src/lib/invoices/supplier-invoice-ingest-matcher.ts:supplierInvoiceIngestMatcher"),
)
