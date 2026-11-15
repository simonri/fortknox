"""event_log retention (port of the query in src/app/api/events/cleanup/cron/route.ts).

Differentiated retention, declared in .compliance/ropa.yaml (id: mcp.telemetry):

- delivery events (invoice.created, transaction.synced, ...): 30 days. They exist for external automation polling and
  go stale fast;
- agent telemetry (mcp.*, agent.*): 180 days. Error-rate trends and skill-load correlation need more than a month.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DELIVERY_RETENTION_DAYS = 30
TELEMETRY_RETENTION_DAYS = 180


@dataclass(frozen=True, slots=True)
class CleanupResult:
  deleted_delivery: int
  deleted_telemetry: int
  delivery_cutoff: datetime
  telemetry_cutoff: datetime

  @property
  def deleted(self) -> int:
    return self.deleted_delivery + self.deleted_telemetry


async def cleanup_event_log(session: AsyncSession, now: datetime | None = None) -> CleanupResult:
  """Delete the rows past their retention, in two passes. The caller commits."""
  now = now or datetime.now(UTC)
  # `setDate(getDate() - n)`: n calendar days back (a UTC process, so no DST shift).
  delivery_cutoff = now - timedelta(days=DELIVERY_RETENTION_DAYS)
  telemetry_cutoff = now - timedelta(days=TELEMETRY_RETENTION_DAYS)

  # Pass 1: delivery events past 30 days; telemetry is left to pass 2.
  delivery = await session.execute(
    text("DELETE FROM event_log WHERE created_at < :cutoff AND event_type NOT LIKE 'mcp.%' AND event_type NOT LIKE 'agent.%'"),
    {"cutoff": delivery_cutoff},
  )
  # Pass 2: everything past 180 days, which catches the telemetry rows pass 1 skipped.
  telemetry = await session.execute(text("DELETE FROM event_log WHERE created_at < :cutoff"), {"cutoff": telemetry_cutoff})

  return CleanupResult(
    deleted_delivery=delivery.rowcount or 0,  # type: ignore[attr-defined]
    deleted_telemetry=telemetry.rowcount or 0,  # type: ignore[attr-defined]
    delivery_cutoff=delivery_cutoff,
    telemetry_cutoff=telemetry_cutoff,
  )
