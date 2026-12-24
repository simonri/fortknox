"""Open Payments as ingest sees it (port of src/lib/bank-feed/ingest-feed.ts; contract api.transactions.ingest_feed, list
api.common.composition.ingest_feeds). Its rows carry import_source 'open_payments' (bank_feed_sync). A sync re-reads rows it
already delivered and adds what the bank enriched since (value date, end-to-end id, counterparty), and a bankgiro deposit or
payout arrives with its split.
"""

from api.transactions.bank_aggregator import OPEN_PAYMENTS_AGGREGATOR
from api.transactions.ingest_feed import IngestFeed

OPEN_PAYMENTS_INGEST_FEED = IngestFeed(import_source=OPEN_PAYMENTS_AGGREGATOR, module="bank-feed", rereads_stored_rows=True, carries_splits=True)
