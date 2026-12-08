"""The bank-line ingest matchers ingest runs on every new row (and the re-read passes on a re-read one), in this order
(port of src/lib/composition/ingest-matchers.ts; contract api.transactions.ingest_matcher). Each matcher lives with the
block that owns it.

Nothing here reads a package switch. Behind INGEST_PACKAGE_GATING (off), ingest skips the matchers of a package that is
switched off with nothing open, by each matcher's module; otherwise every matcher runs for every company.
"""

from api.invoices.collections_ingest_matcher import COLLECTIONS_SWEEP_INGEST_MATCHER
from api.invoices.customer_invoice_ingest_matcher import CUSTOMER_INVOICE_INGEST_MATCHER
from api.invoices.rot_rut_ingest_matchers import ROT_RUT_PAYOUT_INGEST_MATCHER, ROT_RUT_PAYOUT_SET_INGEST_MATCHER
from api.invoices.supplier_invoice_ingest_matcher import SUPPLIER_INVOICE_INGEST_MATCHER
from api.transactions.ingest_matcher import IngestMatcher
from api.transactions.payments.order_ingest_matcher import PAYMENT_ORDER_INGEST_MATCHER

INGEST_MATCHERS: tuple[IngestMatcher, ...] = (
  CUSTOMER_INVOICE_INGEST_MATCHER,
  PAYMENT_ORDER_INGEST_MATCHER,
  SUPPLIER_INVOICE_INGEST_MATCHER,
  ROT_RUT_PAYOUT_INGEST_MATCHER,
  ROT_RUT_PAYOUT_SET_INGEST_MATCHER,
  COLLECTIONS_SWEEP_INGEST_MATCHER,
)
