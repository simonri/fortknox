"""The event outbox RPCs, ported from SQL (db_objects python_service): enqueue_event, claim_event_deliveries,
complete_event_deliveries and fail_event_delivery.

Each is one statement (or two for enqueue_event) as the SQL function was, so a kick racing the cron claims disjoint rows
(FOR UPDATE SKIP LOCKED). The SECURITY DEFINER RPCs autocommitted; the dispatcher commits after each of its calls to
keep that (api.events.outbox_dispatcher). event_outbox is company scoped, so these run as raw SQL, as the service role
read it, never through the ORM's tenancy filter.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import BigInteger, Integer, Text, bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession


class InvalidParameterValue(ValueError):
  """SQLSTATE 22023 (invalid_parameter_value), as the SQL functions raised it."""

  sqlstate = "22023"


@dataclass(frozen=True, slots=True)
class ClaimedDelivery:
  """One row of claim_event_deliveries."""

  outbox_id: int
  consumer_id: str
  attempts: int
  lease_until: datetime | None
  company_id: UUID | None
  event_type: str
  payload: Any
  created_at: datetime
  inline_result: str | None = None
  """What the bus recorded at the emit; 'deferred' means the dispatcher runs the consumer."""


_INSERT_OUTBOX = (
  text(
    """
  INSERT INTO event_outbox (company_id, event_type, payload, dedupe_key)
  VALUES ((SELECT c.id FROM companies c WHERE c.id = :company_id), :event_type, :payload, :dedupe_key)
  ON CONFLICT (dedupe_key) DO NOTHING
  RETURNING id
  """
  )
  .bindparams(bindparam("payload", type_=JSONB))
  .columns(id=BigInteger)
)

_INSERT_DELIVERIES = text(
  """
  INSERT INTO event_deliveries (outbox_id, consumer_id, inline_result)
  SELECT :outbox_id, c.consumer_id, :inline_results ->> c.consumer_id
    FROM (SELECT DISTINCT unnest(CAST(:consumer_ids AS text[])) AS consumer_id) c
  """
).bindparams(bindparam("inline_results", type_=JSONB))


async def enqueue_event(
  session: AsyncSession,
  *,
  event_type: str,
  company_id: UUID | str | None,
  payload: Any,
  consumer_ids: Sequence[str] | None,
  dedupe_key: str | None = None,
  inline_results: Mapping[str, str] | None = None,
) -> int | None:
  """Write one event and one pending delivery per distinct consumer. None when there is no consumer or the dedupe key is
  already in the outbox; a company id that names no company is stored as NULL."""
  if not consumer_ids:
    return None
  if payload is None:
    raise InvalidParameterValue("p_payload is required")
  outbox_id = (
    await session.execute(
      _INSERT_OUTBOX,
      {"company_id": company_id, "event_type": event_type, "payload": payload, "dedupe_key": dedupe_key},
    )
  ).scalar_one_or_none()
  if outbox_id is None:
    return None
  await session.execute(
    _INSERT_DELIVERIES,
    {"outbox_id": outbox_id, "consumer_ids": list(consumer_ids), "inline_results": None if inline_results is None else dict(inline_results)},
  )
  return int(outbox_id)


_CLAIM = text(
  """
  WITH due AS (
    SELECT d.outbox_id AS due_outbox_id, d.consumer_id AS due_consumer_id
      FROM event_deliveries d
     WHERE d.status IN ('pending', 'claimed')
       AND (d.lease_until IS NULL OR d.lease_until <= now())
     ORDER BY d.outbox_id, d.consumer_id
     LIMIT :limit
     FOR UPDATE SKIP LOCKED
  ),
  leased AS (
    UPDATE event_deliveries d
       SET status = CASE
             WHEN d.status = 'claimed' AND d.attempts >= :max_attempts THEN 'dead'
             ELSE 'claimed'
           END,
           attempts = CASE
             WHEN d.status = 'claimed' AND d.attempts >= :max_attempts THEN d.attempts
             ELSE d.attempts + 1
           END,
           lease_until = CASE
             WHEN d.status = 'claimed' AND d.attempts >= :max_attempts THEN NULL
             ELSE now() + make_interval(secs => :lease_seconds)
           END,
           last_error = CASE
             WHEN d.status = 'claimed' AND d.attempts >= :max_attempts THEN 'lease expired on the last attempt'
             ELSE d.last_error
           END
      FROM due
     WHERE d.outbox_id = due.due_outbox_id
       AND d.consumer_id = due.due_consumer_id
    RETURNING d.outbox_id AS l_outbox_id, d.consumer_id AS l_consumer_id, d.status AS l_status,
              d.attempts AS l_attempts, d.lease_until AS l_lease_until, d.inline_result AS l_inline_result
  )
  SELECT l.l_outbox_id AS outbox_id, l.l_consumer_id AS consumer_id, l.l_attempts AS attempts,
         l.l_lease_until AS lease_until, o.company_id, o.event_type, o.payload, o.created_at,
         l.l_inline_result AS inline_result
    FROM leased l
    JOIN event_outbox o ON o.id = l.l_outbox_id
   WHERE l.l_status = 'claimed'
   ORDER BY l.l_outbox_id, l.l_consumer_id
  """
).columns(payload=JSONB, attempts=Integer, event_type=Text, consumer_id=Text, inline_result=Text)


async def claim_event_deliveries(session: AsyncSession, *, limit: int | None, lease_seconds: int | None, max_attempts: int | None = 8) -> list[ClaimedDelivery]:
  """Lease up to `limit` due deliveries (pending, or claimed with an expired lease), one attempt each. A claimed delivery
  whose lease ran out on its last attempt goes dead here, with 'lease expired on the last attempt', and is not
  returned."""
  if limit is None or limit < 1 or limit > 1000:
    raise InvalidParameterValue("p_limit must be between 1 and 1000")
  if lease_seconds is None or lease_seconds < 5 or lease_seconds > 3600:
    raise InvalidParameterValue("p_lease_seconds must be between 5 and 3600")
  if max_attempts is None or max_attempts < 1 or max_attempts > 100:
    raise InvalidParameterValue("p_max_attempts must be between 1 and 100")
  rows = (await session.execute(_CLAIM, {"limit": limit, "lease_seconds": lease_seconds, "max_attempts": max_attempts})).all()
  return [ClaimedDelivery(**row._mapping) for row in rows]


_COMPLETE = text(
  """
  UPDATE event_deliveries d
     SET status = 'done',
         done_at = now(),
         lease_until = NULL,
         last_error = NULL
    FROM unnest(CAST(:outbox_ids AS bigint[]), CAST(:consumer_ids AS text[]), CAST(:attempts AS integer[])) AS k(outbox_id, consumer_id, attempt)
   WHERE d.outbox_id = k.outbox_id
     AND d.consumer_id = k.consumer_id
     AND d.status = 'claimed'
     AND d.attempts = k.attempt
  """
)


async def complete_event_deliveries(session: AsyncSession, outbox_ids: Sequence[int], consumer_ids: Sequence[str], attempts: Sequence[int]) -> int:
  """Mark claimed deliveries done, each only while the claim of that attempt still owns it. Answers how many."""
  if not (len(outbox_ids) == len(consumer_ids) == len(attempts)):
    raise InvalidParameterValue("p_outbox_ids, p_consumer_ids and p_attempts must have the same length")
  if len(outbox_ids) > 1000:
    raise InvalidParameterValue("at most 1000 deliveries per call")
  result = await session.execute(_COMPLETE, {"outbox_ids": list(outbox_ids), "consumer_ids": list(consumer_ids), "attempts": list(attempts)})
  return int(result.rowcount)  # type: ignore[attr-defined]


_FAIL = text(
  """
  UPDATE event_deliveries d
     SET status = CASE WHEN d.attempts >= :max_attempts THEN 'dead' ELSE 'pending' END,
         lease_until = CASE
           WHEN d.attempts >= :max_attempts THEN NULL
           ELSE now() + make_interval(secs => :retry_after_seconds)
         END,
         last_error = left(COALESCE(CAST(:error AS text), 'failed'), 1000)
   WHERE d.outbox_id = :outbox_id
     AND d.consumer_id = :consumer_id
     AND d.status = 'claimed'
     AND d.attempts = :attempt
  RETURNING d.status
  """
).columns(status=Text)


async def fail_event_delivery(
  session: AsyncSession,
  *,
  outbox_id: int,
  consumer_id: str,
  attempt: int,
  error: str | None,
  retry_after_seconds: int | None = 60,
  max_attempts: int | None = 8,
) -> str:
  """Back to pending after `retry_after_seconds`, or dead at `max_attempts`; 'lease_lost' when the claim of that attempt
  no longer owns the delivery."""
  if retry_after_seconds is None or retry_after_seconds < 0 or retry_after_seconds > 86400:
    raise InvalidParameterValue("p_retry_after_seconds must be between 0 and 86400")
  if max_attempts is None or max_attempts < 1 or max_attempts > 100:
    raise InvalidParameterValue("p_max_attempts must be between 1 and 100")
  status = (
    await session.execute(
      _FAIL,
      {
        "outbox_id": outbox_id,
        "consumer_id": consumer_id,
        "attempt": attempt,
        "error": error,
        "retry_after_seconds": retry_after_seconds,
        "max_attempts": max_attempts,
      },
    )
  ).scalar_one_or_none()
  return status if status is not None else "lease_lost"


_LAST_ATTEMPT = text(
  """
  SELECT outbox_id, consumer_id FROM event_deliveries
   WHERE status = 'claimed' AND attempts >= :max_attempts
   ORDER BY outbox_id ASC
   LIMIT :limit
  """
)


async def deliveries_on_last_attempt(session: AsyncSession, *, max_attempts: int, limit: int) -> list[tuple[int, str]]:
  rows = (await session.execute(_LAST_ATTEMPT, {"max_attempts": max_attempts, "limit": limit})).all()
  return [(int(row.outbox_id), row.consumer_id) for row in rows]


_DEAD_WITH_ERROR = text(
  """
  SELECT outbox_id, consumer_id, attempts FROM event_deliveries
   WHERE outbox_id = ANY(CAST(:outbox_ids AS bigint[])) AND status = 'dead' AND last_error = :error
  """
)


async def dead_deliveries_with_error(session: AsyncSession, outbox_ids: Sequence[int], error: str) -> list[tuple[int, str, int]]:
  rows = (await session.execute(_DEAD_WITH_ERROR, {"outbox_ids": list(outbox_ids), "error": error})).all()
  return [(int(row.outbox_id), row.consumer_id, int(row.attempts)) for row in rows]


# The handlers' reads, as the service role made them: raw SQL outside the ORM's tenancy filter. The uuid cast sits on the
# parameter, so the primary-key and company_id indexes are used.

_COMPANY = text("SELECT archived_at, name FROM companies WHERE id = CAST(:id AS uuid)")
_USER_EMAIL = text("SELECT email FROM users WHERE id = CAST(:id AS uuid)")
_UNREVOKED_CONNECTIONS = text(
  "SELECT id FROM bank_connections WHERE company_id = CAST(:company_id AS uuid) AND aggregator = :aggregator AND status <> 'revoked'"
)


@dataclass(frozen=True, slots=True)
class CompanyRecord:
  archived_at: datetime | None
  name: str | None


async def read_company(session: AsyncSession, company_id: str) -> CompanyRecord | None:
  row = (await session.execute(_COMPANY, {"id": company_id})).first()
  return CompanyRecord(archived_at=row.archived_at, name=row.name) if row is not None else None


async def read_user_email(session: AsyncSession, user_id: str) -> str | None:
  """The user's email; None when the user is missing or has none."""
  row = (await session.execute(_USER_EMAIL, {"id": user_id})).first()
  return row.email if row is not None else None


async def unrevoked_bank_connection_ids(session: AsyncSession, company_id: str, aggregator: str) -> list[str]:
  """The company's connections of one aggregator that may still hold a consent (any status but 'revoked')."""
  rows = (await session.execute(_UNREVOKED_CONNECTIONS, {"company_id": company_id, "aggregator": aggregator})).all()
  return [str(row.id) for row in rows]
