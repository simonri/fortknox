"""Port of src/lib/bank-feed/__tests__/lease.test.ts (3): the sync lease of an Open Payments connection
(api.transactions.bank_feed_lease). The TS left the four writes to the feed's tests, which mocked them; here they run
against the row (4 cases more)."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.conftest import insert_bank_connection
from api.transactions.bank_feed_lease import (
  RATE_LIMIT_COOLDOWN_MS,
  THROTTLE_COOLDOWN_MS,
  claim_bank_feed_lease,
  hold_bank_feed_lease,
  rate_limit_cooldown_ms,
  release_bank_feed_lease,
  take_over_bank_feed_hold,
  throttle_cooldown_ms,
)
from api.transactions.trigger_sync_contract import SYNC_COOLDOWN_MS, iso_ms, rate_limit_hold_until
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 10, 12, 10, 0, tzinfo=UTC).timestamp() * 1000
HOUR = 60 * 60_000


class TestTheTwoBank429s:
  def test_a_spent_daily_budget_holds_for_the_retry_after_at_least_an_hour_at_most_half_a_day(self) -> None:
    assert rate_limit_cooldown_ms(7200) == 7200_000
    assert rate_limit_cooldown_ms(45) == HOUR
    assert rate_limit_cooldown_ms(48 * 3600) == RATE_LIMIT_COOLDOWN_MS
    assert rate_limit_cooldown_ms(None) == RATE_LIMIT_COOLDOWN_MS

  def test_a_throttle_holds_for_the_retry_after_at_least_a_minute_never_past_an_ordinary_claim(self) -> None:
    assert throttle_cooldown_ms(45) == THROTTLE_COOLDOWN_MS
    assert throttle_cooldown_ms(120) == 120_000
    assert throttle_cooldown_ms(3600) == SYNC_COOLDOWN_MS
    assert throttle_cooldown_ms(None) == THROTTLE_COOLDOWN_MS
    assert throttle_cooldown_ms(-5) == THROTTLE_COOLDOWN_MS

  def test_a_throttle_hold_reads_as_a_cooldown_a_budget_hold_as_the_banks_limit(self) -> None:
    assert rate_limit_hold_until({"sync_lease_until": iso_ms(NOW + throttle_cooldown_ms(3600))}, NOW) is None
    assert rate_limit_hold_until({"sync_lease_until": iso_ms(NOW + rate_limit_cooldown_ms(45))}, NOW) == NOW + HOUR
    assert rate_limit_hold_until({"sync_lease_until": None}, NOW) is None


class Row:
  def __init__(self, session: AsyncSession, connection_id: UUID) -> None:
    self.session, self.id = session, str(connection_id)

  async def set(self, lease: float) -> None:
    await self.session.execute(
      text("UPDATE bank_connections SET sync_lease_until = CAST(CAST(:l AS text) AS timestamptz) WHERE id = :id"),
      {"l": iso_ms(lease), "id": self.id},
    )

  async def lease(self) -> float:
    value = (await self.session.execute(text("SELECT sync_lease_until FROM bank_connections WHERE id = :id"), {"id": self.id})).scalar_one()
    return value.timestamp() * 1000


@pytest_asyncio.fixture
async def row(session: AsyncSession, company: UUID, user: User) -> Row:
  row = Row(session, await insert_bank_connection(session, company, user.id, aggregator="open_payments", bic="SWEDSESS"))
  await row.set(NOW)
  return row


@pytest.mark.asyncio
class TestTheLeaseOnTheRow:
  async def test_one_caller_wins_a_free_lease_and_an_enable_banking_row_is_never_claimed(self, row: Row, company: UUID, user: User) -> None:
    assert await claim_bank_feed_lease(row.session, row.id, NOW) is True
    assert await row.lease() == NOW + SYNC_COOLDOWN_MS
    assert await claim_bank_feed_lease(row.session, row.id, NOW + 1) is False
    enable_banking = await insert_bank_connection(row.session, company, user.id)
    assert await claim_bank_feed_lease(row.session, str(enable_banking), NOW) is False

  async def test_a_hold_is_taken_over_only_while_the_lease_carries_the_value_read(self, row: Row) -> None:
    await row.set(NOW + 6 * HOUR)
    assert await take_over_bank_feed_hold(row.session, row.id, iso_ms(NOW + 5 * HOUR), NOW) is False
    assert await take_over_bank_feed_hold(row.session, row.id, iso_ms(NOW + 6 * HOUR), NOW) is True
    assert await row.lease() == NOW + SYNC_COOLDOWN_MS

  async def test_a_claim_is_given_back_but_a_hold_written_meanwhile_stays(self, row: Row) -> None:
    await claim_bank_feed_lease(row.session, row.id, NOW)
    await release_bank_feed_lease(row.session, row.id, iso_ms(NOW + SYNC_COOLDOWN_MS), NOW)
    assert await row.lease() == NOW
    await row.set(NOW + 6 * HOUR)
    await release_bank_feed_lease(row.session, row.id, iso_ms(NOW + SYNC_COOLDOWN_MS), NOW)
    assert await row.lease() == NOW + 6 * HOUR

  async def test_a_hold_only_ever_extends(self, row: Row) -> None:
    await hold_bank_feed_lease(row.session, row.id, NOW + HOUR)
    await hold_bank_feed_lease(row.session, row.id, NOW + 1000)
    assert await row.lease() == NOW + HOUR
