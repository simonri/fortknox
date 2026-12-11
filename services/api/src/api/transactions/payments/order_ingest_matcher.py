"""The payment order ingest pass (src/lib/payments/orders/ingest-matcher.ts).

Typed stub (RULINGS 1): the pass's metadata at f55bc8614, its functions PortStubs. Needed by platform.api.09
(api.common.composition.ingest_matchers); banking.api.14 ports the file.
"""

from api.common.port_stub import port_stub_callable
from api.transactions.ingest_matcher import IngestMatcher

_SOURCE = "src/lib/payments/orders/ingest-matcher.ts:paymentOrderIngestMatcher"

PAYMENT_ORDER_INGEST_MATCHER = IngestMatcher(
  id="payment-order",
  order=310,
  module="payments",
  direction="expense",
  on_reread=True,
  prepare=port_stub_callable(_SOURCE),
  match=port_stub_callable(_SOURCE),
)
