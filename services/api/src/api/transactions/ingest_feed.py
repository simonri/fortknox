"""What ingest_transactions needs to know about the feed a row came from, keyed by the row's import_source (port of
src/lib/transactions/ingest-feed.ts): the plug-in point through which a bank feed tells the bank side how its rows behave,
so the bank side never names a feed. The static list ingest reads is api.common.composition.ingest_feeds; each entry lives
with the block that owns the feed. An import_source no entry names gets neither treatment below."""

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class IngestFeed:
  import_source: str
  module: str
  """The lib/modules id of the block that owns the feed (Accounted's module ids, verbatim)."""
  rereads_stored_rows: bool
  """The feed re-reads rows it already delivered and adds what the bank enriched since: a batch's stored rows are read
  whole so a re-read can update them (enrichment_patch)."""
  carries_splits: bool
  """A row may carry its Bankgirot split (raw.parts), stored beside the row."""


def feed_rereads_stored_rows(feeds: Sequence[IngestFeed], import_source: str | None) -> bool:
  """True when a feed in `feeds` delivers `import_source` and re-reads its stored rows."""
  return any(feed.rereads_stored_rows and feed.import_source == import_source for feed in feeds)


def feed_carries_splits(feeds: Sequence[IngestFeed], import_source: str | None) -> bool:
  """True when a feed in `feeds` delivers `import_source` and its rows may carry a split."""
  return any(feed.carries_splits and feed.import_source == import_source for feed in feeds)
