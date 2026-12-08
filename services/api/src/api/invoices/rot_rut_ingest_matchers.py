"""The ROT/RUT payout ingest passes (src/lib/invoices/rot-rut-ingest-matchers.ts).

Typed stubs (RULINGS 1): the passes' metadata at f55bc8614, their functions PortStubs. Needed by platform.api.09
(api.common.composition.ingest_matchers); invoicing.api.26 ports the file.
"""

from api.common.port_stub import port_stub_callable
from api.transactions.ingest_matcher import IngestMatcher

_PAYOUT = "src/lib/invoices/rot-rut-ingest-matchers.ts:rotRutPayoutIngestMatcher"
_PAYOUT_SET = "src/lib/invoices/rot-rut-ingest-matchers.ts:rotRutPayoutSetIngestMatcher"

ROT_RUT_PAYOUT_INGEST_MATCHER = IngestMatcher(
  id="rot-rut-payout",
  order=330,
  module="invoicing",
  direction="income",
  on_reread=False,
  prepare=port_stub_callable(_PAYOUT),
  match=port_stub_callable(_PAYOUT),
)

ROT_RUT_PAYOUT_SET_INGEST_MATCHER = IngestMatcher(
  id="rot-rut-payout-set",
  order=340,
  module="invoicing",
  direction="income",
  on_reread=False,
  prepare=port_stub_callable(_PAYOUT_SET),
  match=port_stub_callable(_PAYOUT_SET),
)
