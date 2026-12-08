"""The collections sweep ingest pass (src/lib/collections/ingest-matcher.ts).

Typed stub (RULINGS 1): the pass's metadata at f55bc8614, its functions PortStubs. Needed by platform.api.09
(api.common.composition.ingest_matchers); invoicing.api.18 ports the file.
"""

from api.common.port_stub import port_stub_callable
from api.transactions.ingest_matcher import IngestMatcher

_SOURCE = "src/lib/collections/ingest-matcher.ts:collectionsSweepIngestMatcher"

COLLECTIONS_SWEEP_INGEST_MATCHER = IngestMatcher(
  id="collections-sweep",
  order=900,
  module="collections",
  direction="income",
  on_reread=False,
  match=port_stub_callable(_SOURCE),
  finish=port_stub_callable(_SOURCE),
)
