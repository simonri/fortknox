"""The bank feeds whose rows ingest treats by their import_source (port of src/lib/composition/ingest-feeds.ts; contract
api.transactions.ingest_feed): a hand-written static list. Each feed lives with the block that owns it."""

from api.transactions.bank_feed_ingest_feed import OPEN_PAYMENTS_INGEST_FEED
from api.transactions.ingest_feed import IngestFeed

INGEST_FEEDS: tuple[IngestFeed, ...] = (OPEN_PAYMENTS_INGEST_FEED,)
