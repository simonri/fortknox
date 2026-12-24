"""The shared bank sync lease (port of src/extensions/general/enable-banking/lib/sync-lease.ts, ported early by
banking.api.01); the ordinary claim's length and how a held lease is read are api.transactions.trigger_sync_contract's.

bank_connections.sync_lease_until: every sync (the hourly cron, "Synka nu", an agent) claims it before the bank is
called, so overlapping runs never double up. A bank 429 holds it for the cooldown on every connection of the
session: retrying next run would only spend another refused call.
"""

from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.open_banking.api_client import AspspUnavailableError, ConnectorSyncError
from api.transactions.trigger_sync_contract import SYNC_COOLDOWN_MS as SYNC_COOLDOWN_MS
from api.transactions.trigger_sync_contract import iso_ms as iso_ms
from api.transactions.trigger_sync_contract import rate_limit_hold_until as rate_limit_hold_until

log = structlog.get_logger("enable-banking")

DAILY_QUOTA_COOLDOWN_MS = 6 * 60 * 60 * 1000
RATE_LIMIT_COOLDOWN_MS = 60 * 60 * 1000


async def claim_sync_lease(session: AsyncSession, connection_id: str, now: float, duration_ms: float = SYNC_COOLDOWN_MS) -> bool:
  """Take the lease when it is free (`sync_lease_until <= now`); False when someone else holds it."""
  rows = (
    await session.execute(
      text("""UPDATE bank_connections SET sync_lease_until = CAST(CAST(:until AS text) AS timestamptz)
               WHERE id = :id AND sync_lease_until <= CAST(CAST(:now AS text) AS timestamptz) RETURNING id"""),
      {"until": iso_ms(now + duration_ms), "id": connection_id, "now": iso_ms(now)},
    )
  ).all()
  return len(rows) > 0


async def hold_sync_lease(session: AsyncSession, target: dict[str, Any], until: float) -> None:
  """Extend the lease to `until` (never shortening one), on every connection of the session when there is one."""
  scope = "session_id = :key" if target.get("sessionId") else "id = :key"
  await session.execute(
    text(
      "UPDATE bank_connections SET sync_lease_until = CAST(CAST(:until AS text) AS timestamptz)"
      + f" WHERE {scope} AND sync_lease_until < CAST(CAST(:until AS text) AS timestamptz)"
    ),
    {"until": iso_ms(until), "key": target.get("sessionId") or target["connectionId"]},
  )


def rate_limit_cooldown_ms(error: BaseException | Any) -> float | None:
  """How long a bank refusal holds the lease: a daily quota six hours, a 429 the bank's Retry-After within one to six
  hours, a connector 429 an hour; None for any other failure."""
  if isinstance(error, AspspUnavailableError) and error.reason == "rate-limited":
    if (error.rate_limit or {}).get("dailyQuota"):
      return DAILY_QUOTA_COOLDOWN_MS
    retry_after_ms = ((error.rate_limit or {}).get("retryAfterSeconds") or 0) * 1000
    return min(max(retry_after_ms, RATE_LIMIT_COOLDOWN_MS), DAILY_QUOTA_COOLDOWN_MS)
  if isinstance(error, ConnectorSyncError) and error.status == 429:
    return RATE_LIMIT_COOLDOWN_MS
  return None


async def apply_rate_limit_cooldown(session: AsyncSession, connection: dict[str, Any], error: BaseException, now: float) -> float | None:
  """Hold the lease for a rate-limited failure; the cooldown applied, or None. A failed hold is logged, not raised."""
  cooldown = rate_limit_cooldown_ms(error)
  if cooldown is None:
    return None
  try:
    async with session.begin_nested():
      await hold_sync_lease(session, {"connectionId": str(connection["id"]), "sessionId": connection.get("session_id")}, now + cooldown)
  except Exception as lease_error:
    log.error("[enable-banking] failed to hold the rate-limit cooldown", connectionId=str(connection["id"]), message=str(lease_error))  # noqa: TRY400
  return cooldown
