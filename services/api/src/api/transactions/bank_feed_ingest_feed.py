"""The Open Payments feed as ingest treats it (src/lib/bank-feed/ingest-feed.ts).

Typed value stub (RULINGS 1), needed by platform.api.09 (api.common.composition.ingest_feeds); banking.api.11 ports the
file. Pinned by tests/platform/test_composition_bank_side.py.
"""

from api.transactions.ingest_feed import IngestFeed

OPEN_PAYMENTS_INGEST_FEED = IngestFeed(import_source="open_payments", module="bank-feed", rereads_stored_rows=True, carries_splits=True)
