"""Port of src/extensions/general/enable-banking/lib/__tests__/sync-lease.test.ts (14 cases): the shared sync lease
(api.open_banking.sync_lease, ported early by banking.api.01).

The TS recorded the one PostgREST chain each helper built and answered it with queued rows. Here the helpers run
against real bank_connections rows: the recorded filters become which rows move (the conditional `lte`/`lt`, the id or
session scope) and the answered rows the row state the case sets up. A queued `{ error }` is a refused UPDATE."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.open_banking.api_client import AspspUnavailableError, ConnectorSyncError
from api.open_banking.sync_lease import (
  DAILY_QUOTA_COOLDOWN_MS,
  RATE_LIMIT_COOLDOWN_MS,
  SYNC_COOLDOWN_MS,
  apply_rate_limit_cooldown,
  claim_sync_lease,
  hold_sync_lease,
  iso_ms,
  rate_limit_cooldown_ms,
  rate_limit_hold_until,
)
from api.tests.banking.conftest import refuse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 9, 2, 5, tzinfo=UTC).timestamp() * 1000
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def rate_limited(rate_limit: dict[str, Any]) -> AspspUnavailableError:
  return AspspUnavailableError(429, "Too Many Requests", "rate-limited", None, rate_limit)


async def _connection(session: AsyncSession, company: UUID, user: User, *, lease_ms: float | None = None, session_id: str | None = "sess-1") -> str:
  values = {
    "id": uuid4(),
    "u": user.id,
    "c": company,
    "s": session_id,
    "l": EPOCH if lease_ms is None else datetime.fromtimestamp(lease_ms / 1000, UTC),
  }
  await session.execute(
    text(
      """INSERT INTO bank_connections (id, user_id, company_id, bank_name, status, session_id, sync_lease_until)
         VALUES (:id, :u, :c, 'Testbanken', 'active', :s, :l)"""
    ),
    values,
  )
  return str(values["id"])


async def _lease(session: AsyncSession, connection_id: str) -> str:
  value = (await session.execute(text("SELECT sync_lease_until FROM bank_connections WHERE id = :id"), {"id": connection_id})).scalar_one()
  return iso_ms(value.timestamp() * 1000)


@pytest.mark.asyncio
class TestClaimSyncLease:
  async def test_claims_with_one_conditional_update_and_reports_the_win(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection_id = await _connection(session, company, user, lease_ms=NOW)  # lte now: free
    assert await claim_sync_lease(session, connection_id, NOW) is True
    assert await _lease(session, connection_id) == iso_ms(NOW + SYNC_COOLDOWN_MS)

  async def test_reports_a_loss_when_the_lease_is_held(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection_id = await _connection(session, company, user, lease_ms=NOW + 1)
    assert await claim_sync_lease(session, connection_id, NOW) is False
    assert await _lease(session, connection_id) == iso_ms(NOW + 1)


@pytest.mark.asyncio
class TestHoldSyncLease:
  async def test_only_ever_extends_and_covers_the_whole_session_when_given_one(self, session: AsyncSession, company: UUID, user: User) -> None:
    until = NOW + DAILY_QUOTA_COOLDOWN_MS
    own = await _connection(session, company, user)
    sibling = await _connection(session, company, user)
    longer = await _connection(session, company, user, lease_ms=until + 60_000)
    elsewhere = await _connection(session, company, user, session_id="sess-2")
    await hold_sync_lease(session, {"connectionId": own, "sessionId": "sess-1"}, until)
    assert await _lease(session, own) == iso_ms(until)
    assert await _lease(session, sibling) == iso_ms(until)
    assert await _lease(session, longer) == iso_ms(until + 60_000)  # never shortened
    assert await _lease(session, elsewhere) == iso_ms(EPOCH.timestamp() * 1000)

  async def test_falls_back_to_the_one_connection_without_a_session(self, session: AsyncSession, company: UUID, user: User) -> None:
    own = await _connection(session, company, user)
    sibling = await _connection(session, company, user)
    await hold_sync_lease(session, {"connectionId": own, "sessionId": None}, NOW)
    assert await _lease(session, own) == iso_ms(NOW)
    assert await _lease(session, sibling) == iso_ms(EPOCH.timestamp() * 1000)


class TestRateLimitCooldownMs:
  def test_sits_out_a_daily_quota_for_hours(self) -> None:
    assert rate_limit_cooldown_ms(rate_limited({"dailyQuota": True})) == DAILY_QUOTA_COOLDOWN_MS

  def test_sits_out_at_least_the_next_hourly_run_on_a_burst_limit(self) -> None:
    assert rate_limit_cooldown_ms(rate_limited({"dailyQuota": False, "retryAfterSeconds": 30})) == RATE_LIMIT_COOLDOWN_MS

  def test_honours_a_longer_retry_after_capped_at_the_daily_cooldown(self) -> None:
    assert rate_limit_cooldown_ms(rate_limited({"dailyQuota": False, "retryAfterSeconds": 2 * 3600})) == 2 * 3600 * 1000
    assert rate_limit_cooldown_ms(rate_limited({"dailyQuota": False, "retryAfterSeconds": 99 * 3600})) == DAILY_QUOTA_COOLDOWN_MS

  def test_treats_a_429_from_the_connector_hop_the_same_way(self) -> None:
    assert rate_limit_cooldown_ms(ConnectorSyncError(429, "HTTP_429", "")) == RATE_LIMIT_COOLDOWN_MS

  def test_is_null_for_every_other_failure(self) -> None:
    assert rate_limit_cooldown_ms(RuntimeError("ASPSP 500")) is None
    assert rate_limit_cooldown_ms(AspspUnavailableError(400, "", "ladder-exhausted", None)) is None
    assert rate_limit_cooldown_ms(ConnectorSyncError(None, "CONNECTOR_TIMEOUT", "")) is None


@pytest.mark.asyncio
class TestApplyRateLimitCooldown:
  async def test_does_not_touch_the_database_for_a_failure_that_is_not_a_rate_limit(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection_id = await _connection(session, company, user)
    async with refuse(session, "bank_connections", "UPDATE", "no write expected", "P0001"):
      assert await apply_rate_limit_cooldown(session, {"id": connection_id}, RuntimeError("boom"), NOW) is None
    assert await _lease(session, connection_id) == iso_ms(EPOCH.timestamp() * 1000)

  async def test_never_throws_on_top_of_the_failure_being_handled(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection_id = await _connection(session, company, user)
    async with refuse(session, "bank_connections", "UPDATE", "db down", "57P01"):
      cooldown = await apply_rate_limit_cooldown(session, {"id": connection_id, "session_id": "sess-1"}, rate_limited({"dailyQuota": True}), NOW)
    assert cooldown == DAILY_QUOTA_COOLDOWN_MS


class TestRateLimitHoldUntil:
  now = datetime(2026, 9, 20, 10, tzinfo=UTC).timestamp() * 1000

  def lease(self, ms: float) -> dict[str, Any]:
    return {"sync_lease_until": iso_ms(self.now + ms)}

  def test_reads_a_lease_held_longer_than_one_ordinary_window_as_a_rate_limit_cooldown(self) -> None:
    assert rate_limit_hold_until(self.lease(RATE_LIMIT_COOLDOWN_MS), self.now) == self.now + RATE_LIMIT_COOLDOWN_MS
    assert rate_limit_hold_until(self.lease(DAILY_QUOTA_COOLDOWN_MS), self.now) == self.now + DAILY_QUOTA_COOLDOWN_MS

  def test_never_reads_an_ordinary_claim_or_hold_as_a_rate_limit(self) -> None:
    assert rate_limit_hold_until(self.lease(SYNC_COOLDOWN_MS), self.now) is None
    assert rate_limit_hold_until(self.lease(60_000), self.now) is None

  def test_is_null_once_expired_for_the_epoch_default_and_for_a_missing_or_bad_value(self) -> None:
    assert rate_limit_hold_until(self.lease(-1000), self.now) is None
    assert rate_limit_hold_until({"sync_lease_until": "1970-01-01T00:00:00.000Z"}, self.now) is None
    assert rate_limit_hold_until({}, self.now) is None
    assert rate_limit_hold_until({"sync_lease_until": "not a date"}, self.now) is None
