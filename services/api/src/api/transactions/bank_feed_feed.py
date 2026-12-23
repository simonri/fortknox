"""One sync of an Open Payments connection (src/lib/bank-feed/feed.ts, banking.api.11).

Stub (PLAN 4.10) for the sync cron (bank_feed_cron), with the message it parks an expired consent with (RULINGS 1)."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

CONSENT_EXPIRED_MESSAGE = "Samtycket till banken har löpt ut. Koppla banken igen med BankID för att fortsätta synka."


async def run_open_payments_sync(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, Any]:
  """runOpenPaymentsSync. `input_`: {companyId, userId, connectionId, log, trigger, unattended, connect, deadlineMs, signer?,
  window?, ingest?, now?}. Answers `{ok: True, enriched_updated?, window_enriched?, ...}` or `{ok: False, code,
  deadline_reached?, ...}`; `deadline_reached` when `deadlineMs` stopped it between two accounts."""
  raise PortStub("src/lib/bank-feed/feed.ts:runOpenPaymentsSync")
