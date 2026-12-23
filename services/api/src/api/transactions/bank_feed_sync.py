"""Reading an Open Payments account (src/lib/bank-feed/sync.ts, banking.api.12). Stub (PLAN 4.10) for the Open Payments
branch of api.open_banking.sync (banking.delta.07) and the sync cron (bank_feed_feed)."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def sync_open_payments_account(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, Any]:
  """syncOpenPaymentsAccount: one account's booked rows through Connect's AIS family, with the SyncResult keys of
  api.open_banking.sync. `input_`: {companyId, userId, connectionId, account, fromDate, toDate, bankRoute, party,
  ingest, bankName?, options: {skipAutoCategorization?, rawInsertOnly?}, connect?, now?, includeEnrichment?, onStored?}.
  bank_feed_feed also reads `enrichedUpdated?` and `enrichment?` {lastEnrichedAt, windowEnriched} of the answer, and
  `onStored(ids)` tells it which rows are stored before a later step fails. Failures are api.transactions.bank_feed_errors.

  Each write (an archived page, its arrival, an ingested row) needs a savepoint of its own: bank_feed_feed rolls back an
  aborted transaction, and the rows this account already stored would go with it, where the TS keeps and announces them."""
  raise PortStub("src/lib/bank-feed/sync.ts:syncOpenPaymentsAccount")
