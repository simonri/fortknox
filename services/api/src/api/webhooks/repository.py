"""The webhook delivery queue RPCs, ported from SQL (db_objects python_service): claim_due_webhook_deliveries and
recover_stuck_webhook_deliveries.

Both are one statement each (a CTE with FOR UPDATE SKIP LOCKED feeding an UPDATE ... RETURNING), as the SQL functions
were, so a kick racing the cron claims disjoint rows. The caller commits right after: the SECURITY DEFINER RPCs
autocommitted, and their locks must be gone before any POST is issued.

The SQL versions refused any caller but the service role (`auth.role() IS DISTINCT FROM 'service_role'`); Fortknox has no
database roles (PLAN 4.1 step 4) and these are only reachable from the dispatcher, so that check is gone.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Integer, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession


class InvalidParameterValue(ValueError):
  """SQLSTATE 22023 (invalid_parameter_value), as the SQL functions raised it."""

  sqlstate = "22023"


@dataclass(frozen=True, slots=True)
class DueDelivery:
  id: UUID
  webhook_id: UUID
  company_id: UUID
  event_type: str
  payload: Any
  previous_attributes: Any
  api_version: str
  attempts: int


@dataclass(frozen=True, slots=True)
class RecoveredDelivery:
  id: UUID
  status: str
  attempts: int


_CLAIM = text(
  """
  WITH due AS (
    SELECT wd.id
      FROM webhook_deliveries wd
     WHERE wd.status IN ('pending', 'failed')
       AND wd.next_attempt_at <= :now
       AND wd.webhook_id IS NOT NULL
     ORDER BY wd.next_attempt_at ASC
     LIMIT :batch_size
     FOR UPDATE SKIP LOCKED
  )
  UPDATE webhook_deliveries wd
     SET status = 'in_flight'
    FROM due
   WHERE wd.id = due.id
  RETURNING wd.id, wd.webhook_id, wd.company_id, wd.event_type, wd.payload, wd.previous_attributes, wd.api_version, wd.attempts
  """
).columns(payload=JSONB, previous_attributes=JSONB, attempts=Integer, event_type=Text, api_version=Text)


async def claim_due_webhook_deliveries(session: AsyncSession, batch_size: int | None, now: datetime) -> list[DueDelivery]:
  """Atomically claim up to `batch_size` due deliveries (pending, or failed and past next_attempt_at, with a webhook),
  oldest due first, flipping them to in_flight. Rows locked by a concurrent claim are skipped, not waited for."""
  # A zero or negative batch would degenerate into a no-op; a runaway one could lock too many rows in one tick.
  if batch_size is None or batch_size <= 0 or batch_size > 1000:
    raise InvalidParameterValue(f"p_batch_size must be in (0, 1000]; got {'NULL' if batch_size is None else batch_size}")
  rows = (await session.execute(_CLAIM, {"batch_size": batch_size, "now": now})).all()
  return [DueDelivery(**row._mapping) for row in rows]


_RECOVER = text(
  """
  WITH stuck AS (
    SELECT wd.id
      FROM webhook_deliveries wd
     WHERE wd.status = 'in_flight'
       AND wd.updated_at < :stuck_before
     FOR UPDATE SKIP LOCKED
  )
  UPDATE webhook_deliveries wd
     SET attempts = wd.attempts + 1,
         status = CASE WHEN wd.attempts + 1 >= :max_attempts THEN 'dead' ELSE 'failed' END,
         next_attempt_at = CASE WHEN wd.attempts + 1 >= :max_attempts
                                THEN wd.next_attempt_at
                                ELSE CAST(:now AS timestamptz) + (
                                  (CAST(:backoff AS integer[]))[least(wd.attempts + 1, :backoff_len)]
                                  * interval '1 second'
                                ) END,
         error = CASE WHEN wd.attempts + 1 >= :max_attempts
                      THEN 'attempts_exhausted:in_flight_timeout'
                      ELSE 'recovered_from_in_flight_timeout' END
    FROM stuck
   WHERE wd.id = stuck.id
     AND wd.status = 'in_flight'
  RETURNING wd.id, wd.status, wd.attempts
  """
)


async def recover_stuck_webhook_deliveries(
  session: AsyncSession,
  *,
  stuck_before: datetime | None,
  max_attempts: int | None,
  backoff: list[int] | tuple[int, ...] | None,
  now: datetime,
) -> list[RecoveredDelivery]:
  """Sweep in_flight rows older than `stuck_before` back into the retry queue, charging an attempt for the stall: to
  'failed' on the same backoff markFailedForRetry uses (index = attempts before this one, clamped to the last step), or
  to 'dead' (attempts_exhausted:in_flight_timeout) at the cap.

  `status = 'in_flight'` stays in the outer UPDATE's WHERE: under READ COMMITTED a row that raced to a terminal state
  between scan and lock fails re-evaluation and is skipped, so the immutability trigger never fires."""
  if stuck_before is None:
    raise InvalidParameterValue("p_stuck_before is required")
  if max_attempts is None or max_attempts <= 0:
    raise InvalidParameterValue(f"p_max_attempts must be > 0; got {'NULL' if max_attempts is None else max_attempts}")
  # A missing, empty or non-positive backoff would re-arm swept rows for immediate re-claim: the strand loop this
  # exists to bound.
  if not backoff:
    raise InvalidParameterValue("p_backoff must be a non-empty int[] of retry delays in seconds")
  if any(v is None or v <= 0 for v in backoff):
    raise InvalidParameterValue("p_backoff entries must all be > 0 seconds")

  rows = (
    await session.execute(
      _RECOVER,
      {"stuck_before": stuck_before, "max_attempts": max_attempts, "now": now, "backoff": list(backoff), "backoff_len": len(backoff)},
    )
  ).all()
  return [RecoveredDelivery(id=row.id, status=row.status, attempts=row.attempts) for row in rows]
