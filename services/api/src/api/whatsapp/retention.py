"""The WhatsApp channel's daily GDPR retention purge (src/extensions/general/whatsapp-inbox/lib/retention.ts), run by the
`whatsapp.inbox_retention` actor.

The receipt itself is 7-year WORM räkenskapsinformation (BFL 7 kap) and is untouched here; everything conversational
around it is short-lived. Each pass enforces the retention table in the record of processing activities
(whatsapp.receipt_intake):

1. Rows with no phone_link_id (unknown senders, plus rows orphaned by a link deletion) are deleted after 30 days:
   pre-binding traffic has no contractual basis to keep, only the abuse-throttle window.
2. Chat transcripts (body_text and raw_payload) are purged after 90 days. The row skeleton survives for audit: wamid,
   direction, timestamps, processing_status and inbox_item_id keep the "a message existed and produced this Underlag
   row" trail without the content.
3. Link codes are deleted 24h after expiry, used or not.
4. Sender rate counters older than 2 days are deleted: window keys are minute/day, so older ones are never read again.
5. Revoked phone links are crypto-shredded 90 days after revocation: phone_enc is cleared. phone_hash stays (the same
   phone linking again must still be resolvable) and phone_masked stays (display in any audit surface).

Every pass is idempotent (its predicate only matches rows still carrying the data) and isolated: one failing table never
blocks the purge of another. The transcript purge loops in batches under a wall-clock budget; tomorrow's run picks up
the remainder.
"""

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.whatsapp import repository

log = create_logger("whatsapp-inbox/retention")

TRANSCRIPT_RETENTION_DAYS = 90
UNKNOWN_SENDER_RETENTION_DAYS = 30
LINK_CODE_GRACE_HOURS = 24
RATE_COUNTER_RETENTION_DAYS = 2
REVOKED_LINK_SHRED_DAYS = 90

BATCH = 200
# The actor's run has the cron route's 300s; this leaves headroom.
_TIME_BUDGET_SECONDS = 4 * 60


class RetentionSummary(TypedDict):
  purgedTranscripts: int
  deletedUnknownSenderMessages: int
  deletedLinkCodes: int
  deletedRateCounters: int
  shreddedRevokedLinks: int


async def run_retention(session: AsyncSession) -> RetentionSummary:
  """Run one retention pass. Never raises."""
  summary = RetentionSummary(purgedTranscripts=0, deletedUnknownSenderMessages=0, deletedLinkCodes=0, deletedRateCounters=0, shreddedRevokedLinks=0)
  now = datetime.now(UTC)
  started = time.monotonic()

  # Before the transcript purge, so a row that is both link-less and past 90 days is deleted outright.
  async def unknown_senders() -> None:
    summary["deletedUnknownSenderMessages"] = await repository.delete_unlinked_messages(session, now - timedelta(days=UNKNOWN_SENDER_RETENTION_DAYS))

  async def transcripts() -> None:
    cutoff = now - timedelta(days=TRANSCRIPT_RETENTION_DAYS)
    while time.monotonic() - started < _TIME_BUDGET_SECONDS:
      ids = await repository.read_messages_with_content(session, cutoff, BATCH)
      if not ids:
        break
      await repository.purge_message_content(session, ids)
      summary["purgedTranscripts"] += len(ids)
      if len(ids) < BATCH:
        break

  async def link_codes() -> None:
    summary["deletedLinkCodes"] = await repository.delete_link_codes(session, now - timedelta(hours=LINK_CODE_GRACE_HOURS))

  async def rate_counters() -> None:
    summary["deletedRateCounters"] = await repository.delete_rate_counters(session, now - timedelta(days=RATE_COUNTER_RETENTION_DAYS))

  async def revoked_links() -> None:
    summary["shreddedRevokedLinks"] = await repository.shred_revoked_links(session, now - timedelta(days=REVOKED_LINK_SHRED_DAYS))

  passes: list[tuple[str, Callable[[], Awaitable[None]]]] = [
    ("unknown-sender delete", unknown_senders),
    ("transcript purge", transcripts),
    ("link-code cleanup", link_codes),
    ("rate-counter cleanup", rate_counters),
    ("revoked-link shred", revoked_links),
  ]
  for name, purge in passes:
    try:
      await purge()
    except Exception as e:
      log.error(f"retention: {name} failed", e)  # noqa: TRY400 (the TS log line)
  return summary
