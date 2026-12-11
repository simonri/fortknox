"""The bank feeds whose rows ingest treats by their import_source (src/lib/transactions/ingest-feed.ts).

Typed stub (RULINGS 1) of the IngestFeed shape, copied by platform.api.09 for api.common.composition.ingest_feeds before
banking.api.18 ports the contract file (with feedRereadsStoredRows and feedCarriesSplits); that chunk fills this module
and closes the stubs row.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class IngestFeed:
  import_source: str
  module: str
  """The lib/modules id of the block that owns the feed (Accounted's module ids, verbatim)."""
  rereads_stored_rows: bool
  """A batch's stored rows are read whole, so a re-read can be enriched since."""
  carries_splits: bool
