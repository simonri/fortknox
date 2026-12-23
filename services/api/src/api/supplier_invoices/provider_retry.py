"""Readings the AI provider could not take, and when the inbox sweep reads them again
(src/extensions/general/invoice-inbox/lib/provider-retry.ts). Only what the Inkorg says about an empty reading is ported
here, for GET /items (purchasing.delta.06), with the sweep's call to the retry; the retry itself is purchasing.api.07's."""

import time
from typing import TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.pdf.number_text import js_date_parse_ms
from api.documents.inkorg_items import ReadingRetry
from api.supplier_invoices.mirror_extraction import provider_unavailable_attempt

_MINUTE = 60 * 1000

PROVIDER_RETRY_GAPS_MS = (15 * _MINUTE, 120 * _MINUTE)
"""The least time before each retry, measured from the start of the attempt before it: 15 minutes before the second
reading, two hours before the third."""

PROVIDER_RETRY_MAX_ATTEMPTS = len(PROVIDER_RETRY_GAPS_MS) + 1
"""Readings of one document in all, the upload's included."""

PROVIDER_RETRY_WINDOW_MS = 14 * 24 * 60 * _MINUTE
"""Only items filed this recently are retried. The retries themselves end within about two hours of the upload, by the
cap; the window is wider so an operator can re-queue an outage's backlog by restamping its documents."""


def reading_retry_of(stamp: str | None, item_created_at: str | None, now: float | None = None) -> ReadingRetry | None:
  """What the Inkorg says about an empty reading, from its document's stamp and the item's age: the same cap and window
  the sweep's selection uses, so the page never promises a reading the sweep will not make. `now` is milliseconds since
  the epoch."""
  attempt = provider_unavailable_attempt(stamp)
  if attempt is None:
    return None
  at = time.time() * 1000 if now is None else now
  filed_at = js_date_parse_ms(item_created_at) if item_created_at else None
  if attempt >= PROVIDER_RETRY_MAX_ATTEMPTS or filed_at is None or filed_at <= at - PROVIDER_RETRY_WINDOW_MS:
    return "exhausted"
  return "scheduled" if attempt == 1 else "scheduled_later"


class ProviderRetrySummary(TypedDict):
  attempted: int
  """Documents claimed and read again."""
  read: int
  """Of those, the ones that gave a reading."""
  unavailable: int
  """Of those, the ones the provider still could not take."""


async def retry_provider_unavailable_readings(session: AsyncSession) -> ProviderRetrySummary:
  """retryProviderUnavailableReadings: read again the documents stamped failed:provider_unavailable that are due. Never
  raises. Behaving stub (PLAN 4.10): nothing is read again until purchasing.api.07 ports the retry."""
  return {"attempted": 0, "read": 0, "unavailable": 0}
