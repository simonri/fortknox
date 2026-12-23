"""The sync lease of an Open Payments connection (port of src/lib/bank-feed/lease.ts): bank_connections.sync_lease_until, the
same column every Enable Banking path uses, read with the same rule (trigger_sync_contract.rate_limit_hold_until), so a
connection that moves between the two aggregators keeps one lease.

- Every path that reaches the bank CLAIMS it first (conditional UPDATE, one winner): the cron, "Synka nu", an agent and the
  first import after account selection. An overlapping run never reads the same consent twice.
- A spent daily budget (CONNECTOR_BANK_RATE_LIMITED) HOLDS it until the service's Retry-After, else RATE_LIMIT_COOLDOWN_MS: the
  bank allows four unattended reads a day, and a retry next hour only spends a refused call. That hold, and a failed
  unattended read's, guard the unattended budget only: a person at the screen reads outside it and takes the hold over
  (take_over_bank_feed_hold), which is put back when that read fails.
- The bank's short throttle (CONNECTOR_BANK_THROTTLED, Retry-After of about 45 s) holds it for that long, never past an
  ordinary claim: the next cron window or the next Synka nu may read again.

Each write runs in a savepoint, so a refused one leaves the sync's transaction usable. An instant is epoch ms; `held_until` is
the very text the lease carries.
"""

import math
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions.bank_aggregator import OPEN_PAYMENTS_AGGREGATOR
from api.transactions.trigger_sync_contract import SYNC_COOLDOWN_MS, iso_ms

RATE_LIMIT_COOLDOWN_MS = 12 * 60 * 60 * 1000
"""A spent daily budget without a Retry-After: half a day, the cron's cadence twice."""
THROTTLE_COOLDOWN_MS = 60 * 1000
"""A throttle without a Retry-After: a minute."""
SYNC_DUE_AFTER_MS = 11 * 60 * 60 * 1000
"""The cron syncs an Open Payments connection at most this often: two of the consent's four unattended reads a day."""
UNATTENDED_FAILURE_HOLD_MS = 6 * 60 * 60 * 1000
"""How long a failed unattended read keeps the cron away: a quarter of a day, so a connection whose reads keep failing makes at
most four attempts in 24 hours, the consent's whole budget, and they fall at different times of day. The bank counts every
attempt, a timeout included, and Länsförsäkringar counts over a rolling 24 hours: retrying every cron window spent a whole
day's reads inside one night, and a two-hour hold still spent the next day's before morning (2026-10-15, 2026-10-16)."""

_HOUR_MS = 60 * 60 * 1000


async def _set_lease(session: AsyncSession, connection_id: str, until: str, condition: str, value: str) -> bool:
  async with session.begin_nested():
    rows = (
      await session.execute(
        text(
          "UPDATE bank_connections SET sync_lease_until = CAST(CAST(:until AS text) AS timestamptz)"
          + " WHERE id = CAST(:id AS uuid) AND aggregator = :aggregator"
          + f" AND sync_lease_until {condition} CAST(CAST(:value AS text) AS timestamptz) RETURNING id"
        ),
        {"until": until, "id": connection_id, "aggregator": OPEN_PAYMENTS_AGGREGATOR, "value": value},
      )
    ).all()
  return len(rows) > 0


async def claim_bank_feed_lease(session: AsyncSession, connection_id: str, now: float, duration_ms: float = SYNC_COOLDOWN_MS) -> bool:
  """claimBankFeedLease: atomically claim a free lease. True when this caller won it."""
  return await _set_lease(session, connection_id, iso_ms(now + duration_ms), "<=", iso_ms(now))


async def take_over_bank_feed_hold(session: AsyncSession, connection_id: str, held_until: str, now: float, duration_ms: float = SYNC_COOLDOWN_MS) -> bool:
  """takeOverBankFeedHold: take over a hold for a read that does not spend the budget the hold guards: a person at the
  screen, whose read the bank and Connect do not count. Only while the lease still carries the very value read, so a
  concurrent claim or a newer hold wins. True when this caller took it."""
  return await _set_lease(session, connection_id, iso_ms(now + duration_ms), "=", held_until)


async def release_bank_feed_lease(session: AsyncSession, connection_id: str, held_until: str, now: float) -> None:
  """releaseBankFeedLease: give back a claim this caller holds, so the next caller can read at once. Only while the lease
  still carries that value: a hold written meanwhile (a spent budget) stays."""
  await _set_lease(session, connection_id, iso_ms(now), "=", held_until)


async def hold_bank_feed_lease(session: AsyncSession, connection_id: str, until: float) -> None:
  """holdBankFeedLease: hold the lease until `until` without checking who has it; only ever extends."""
  await _set_lease(session, connection_id, iso_ms(until), "<", iso_ms(until))


def _asked_ms(retry_after_seconds: Any) -> float | None:
  if isinstance(retry_after_seconds, bool) or not isinstance(retry_after_seconds, int | float):
    return None
  return retry_after_seconds * 1000 if math.isfinite(retry_after_seconds) and retry_after_seconds > 0 else None


def rate_limit_cooldown_ms(retry_after_seconds: float | None) -> float:
  """rateLimitCooldownMs: how long a spent budget keeps every path away: the service's Retry-After, at least an hour, at most
  the default."""
  asked = _asked_ms(retry_after_seconds)
  return RATE_LIMIT_COOLDOWN_MS if asked is None else min(max(asked, _HOUR_MS), RATE_LIMIT_COOLDOWN_MS)


def throttle_cooldown_ms(retry_after_seconds: float | None) -> float:
  """throttleCooldownMs: how long a throttle keeps every path away: the bank's Retry-After, at least THROTTLE_COOLDOWN_MS,
  never past an ordinary claim."""
  asked = _asked_ms(retry_after_seconds)
  return min(max(THROTTLE_COOLDOWN_MS if asked is None else asked, THROTTLE_COOLDOWN_MS), SYNC_COOLDOWN_MS)
