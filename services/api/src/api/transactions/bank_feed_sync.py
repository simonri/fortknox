"""Reading an Open Payments account (src/lib/bank-feed/party.ts and sync.ts, banking.api.10 and .12). Stubs (PLAN 4.10)
for the Open Payments branch of api.open_banking.sync (banking.delta.07).
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

UNATTENDED_SIGNER: dict[str, str | None] = {"personalNumber": None, "ipAddress": None, "userAgent": None}
"""No person present: the cron and the balance refresh after an unattended read (party.ts UNATTENDED_SIGNER)."""


async def build_bank_feed_party(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, Any]:
  """buildBankFeedParty: who the bank is asked for. `input_`: {companyId, bic, affiliatedAspspId, psuType, signer,
  userId?, connectionId?}. Answers {ok: True, party, source} or {ok: False, outcome: {ok: False, code, details?}}."""
  raise PortStub("src/lib/bank-feed/party.ts:buildBankFeedParty")


async def sync_open_payments_account(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, Any]:
  """syncOpenPaymentsAccount: one account's booked rows through Connect's AIS family, with the SyncResult keys of
  api.open_banking.sync. `input_`: {companyId, userId, connectionId, account, fromDate, toDate, bankRoute, party,
  ingest, bankName?, options: {skipAutoCategorization?, rawInsertOnly?}, connect?, now?, includeEnrichment?, onStored?}.
  bank_feed_feed also reads `enrichedUpdated?` and `enrichment?` {lastEnrichedAt, windowEnriched} of the answer, and
  `onStored(ids)` tells it which rows are stored before a later step fails. Failures are api.transactions.bank_feed_errors."""
  raise PortStub("src/lib/bank-feed/sync.ts:syncOpenPaymentsAccount")
