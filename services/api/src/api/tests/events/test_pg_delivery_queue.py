"""Ports of src/lib/webhooks/__tests__/claim-due-webhook-deliveries.pg.test.ts and
recover-stuck-webhook-deliveries.pg.test.ts: the two queue RPCs, now Python services (api.webhooks.repository), run
against the migrated database.

Dropped: "requires the service role" (recover). Fortknox has no database roles (PLAN 4.1 step 4); the function is only
reachable from the dispatcher.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.tests.events.conftest import Tenant, delivery_row, insert_delivery, insert_webhook, set_updated_at
from api.tests.fixtures.database import get_database_url
from api.webhooks.dispatcher import MAX_ATTEMPTS, RETRY_BACKOFF_SECONDS, _touch_in_flight
from api.webhooks.repository import InvalidParameterValue, claim_due_webhook_deliveries, recover_stuck_webhook_deliveries
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

BACKOFF = list(RETRY_BACKOFF_SECONDS)


def utcnow() -> datetime:
  return datetime.now(UTC)


async def status_of(session: AsyncSession, delivery_id: UUID) -> str:
  return (await delivery_row(session, delivery_id)).status


async def claimed_ids(session: AsyncSession, batch_size: int = 10, now: datetime | None = None) -> list[UUID]:
  return [d.id for d in await claim_due_webhook_deliveries(session, batch_size, now or utcnow())]


class TestClaimDueWebhookDeliveries:
  @pytest.mark.asyncio
  async def test_claims_a_pending_row_that_is_due(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id)
    delivery_id = await insert_delivery(session, tenant.company_id, webhook_id)
    [claimed] = await claim_due_webhook_deliveries(session, 10, utcnow())
    assert claimed.id == delivery_id
    assert (
      claimed.webhook_id,
      claimed.company_id,
      claimed.event_type,
      claimed.payload,
      claimed.previous_attributes,
      claimed.api_version,
      claimed.attempts,
    ) == (
      webhook_id,
      tenant.company_id,
      "invoice.paid",
      {"id": "inv-1"},
      None,
      "2026-05-12",
      0,
    )
    assert await status_of(session, delivery_id) == "in_flight"

  @pytest.mark.asyncio
  async def test_claims_a_failed_row_that_has_reached_its_retry_deadline(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id)
    delivery_id = await insert_delivery(session, tenant.company_id, webhook_id, status="failed", attempts=2, next_attempt_at=utcnow() - timedelta(minutes=1))
    assert delivery_id in await claimed_ids(session)
    assert await status_of(session, delivery_id) == "in_flight"

  @pytest.mark.asyncio
  async def test_skips_a_row_whose_next_attempt_at_is_still_in_the_future(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id)
    delivery_id = await insert_delivery(session, tenant.company_id, webhook_id, status="failed", next_attempt_at=utcnow() + timedelta(minutes=5))
    assert delivery_id not in await claimed_ids(session)
    assert await status_of(session, delivery_id) == "failed"

  @pytest.mark.asyncio
  async def test_skips_dangling_rows(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await insert_delivery(session, tenant.company_id, None)
    assert delivery_id not in await claimed_ids(session)

  @pytest.mark.asyncio
  async def test_skips_terminal_status_rows(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id)
    delivered = await insert_delivery(session, tenant.company_id, webhook_id, status="delivered")
    dead = await insert_delivery(session, tenant.company_id, webhook_id, status="dead")
    ids = await claimed_ids(session)
    assert delivered not in ids and dead not in ids

  @pytest.mark.asyncio
  async def test_skips_rows_already_in_flight(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id)
    in_flight = await insert_delivery(session, tenant.company_id, webhook_id, status="in_flight")
    assert in_flight not in await claimed_ids(session)
    assert await status_of(session, in_flight) == "in_flight"

  @pytest.mark.asyncio
  async def test_respects_the_batch_size(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id)
    ids = [await insert_delivery(session, tenant.company_id, webhook_id) for _ in range(5)]
    claimed = await claimed_ids(session, batch_size=2)
    assert len(claimed) == 2
    for delivery_id in set(ids) - set(claimed):
      assert await status_of(session, delivery_id) == "pending"

  @pytest.mark.asyncio
  async def test_rejects_out_of_range_batch_sizes(self, session: AsyncSession) -> None:
    for size in (0, -1, 10000, None):
      with pytest.raises(InvalidParameterValue, match="p_batch_size must be in"):
        await claim_due_webhook_deliveries(session, size, utcnow())


@pytest_asyncio.fixture
async def committed(worker_id: str) -> AsyncIterator[tuple[AsyncEngine, UUID]]:
  """A committed due delivery, for the two-connection SKIP LOCKED case; removed afterwards."""
  engine = create_async_engine(get_database_url(worker_id))
  user_id, company_id, webhook_id, delivery_id = uuid4(), uuid4(), uuid4(), uuid4()
  async with engine.begin() as c:
    await c.execute(
      text("INSERT INTO users (id, auth0_sub, email) VALUES (:id, :sub, :e)"), {"id": user_id, "sub": f"auth0|{user_id}", "e": f"{user_id}@test.invalid"}
    )
    await c.execute(
      text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:id, 'Lås AB', 'aktiebolag', :u)"), {"id": company_id, "u": user_id}
    )
    await c.execute(
      text(
        "INSERT INTO webhooks (id, company_id, event_type, webhook_url, secret, name) VALUES (:id, :c, 'invoice.paid', 'https://r.example.com/h', 's', 'n')"
      ),
      {"id": webhook_id, "c": company_id},
    )
    await c.execute(
      text(
        "INSERT INTO webhook_deliveries (id, webhook_id, company_id, event_type, payload, api_version) VALUES (:id, :w, :c, 'invoice.paid', '{}', '2026-05-12')"
      ),
      {"id": delivery_id, "w": webhook_id, "c": company_id},
    )
  try:
    yield engine, delivery_id
  finally:
    async with engine.begin() as c:
      await c.execute(text("DELETE FROM webhook_deliveries WHERE id = :id"), {"id": delivery_id})
      await c.execute(text("DELETE FROM webhooks WHERE id = :id"), {"id": webhook_id})
      await c.execute(text("DELETE FROM company_members WHERE company_id = :id"), {"id": company_id})
      await c.execute(text("DELETE FROM companies WHERE id = :id"), {"id": company_id})
      await c.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
    await engine.dispose()


@pytest.mark.asyncio
async def test_skip_locked_a_concurrent_caller_does_not_see_rows_locked_by_an_in_flight_transaction(committed: tuple[AsyncEngine, UUID]) -> None:
  engine, delivery_id = committed
  async with AsyncSession(engine) as a, AsyncSession(engine) as b:
    a_claim = await claimed_ids(a)
    assert delivery_id in a_claim
    # Without SKIP LOCKED this would wait on a's row lock; the timeout turns a wait into a failure.
    b_claim = await asyncio.wait_for(claimed_ids(b), timeout=5)
    assert delivery_id not in b_claim
    await a.commit()
    await b.rollback()
  async with AsyncSession(engine) as check:
    assert await status_of(check, delivery_id) == "in_flight"
    await check.execute(text("UPDATE webhook_deliveries SET status = 'pending' WHERE id = :id"), {"id": delivery_id})
    await check.commit()


# ── recover_stuck_webhook_deliveries ─────────────────────────────────────────────────────────────────────────────


def stuck_before(seconds: int = 160) -> datetime:
  return utcnow() - timedelta(seconds=seconds)


async def stuck_row(session: AsyncSession, tenant: Tenant, *, attempts: int, status: str = "in_flight", age_s: int = 600) -> UUID:
  webhook_id = await insert_webhook(session, tenant.company_id)
  return await insert_delivery(session, tenant.company_id, webhook_id, status=status, attempts=attempts, updated_at=utcnow() - timedelta(seconds=age_s))


async def sweep(session: AsyncSession, now: datetime | None = None, backoff: Any = BACKOFF, max_attempts: Any = MAX_ATTEMPTS, before: Any = None) -> list[Any]:
  return await recover_stuck_webhook_deliveries(
    session, stuck_before=before if before is not None else stuck_before(), max_attempts=max_attempts, backoff=backoff, now=now or utcnow()
  )


class TestRecoverStuckWebhookDeliveries:
  @pytest.mark.asyncio
  async def test_charges_an_attempt_and_re_arms_an_abandoned_in_flight_row(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await stuck_row(session, tenant, attempts=0)
    p_now = utcnow()
    returned = await sweep(session, p_now)
    [mine] = [r for r in returned if r.id == delivery_id]
    assert (mine.status, mine.attempts) == ("failed", 1)
    row = await delivery_row(session, delivery_id)
    assert (row.attempts, row.status, row.error) == (1, "failed", "recovered_from_in_flight_timeout")
    assert row.next_attempt_at == p_now + timedelta(seconds=BACKOFF[0])

  @pytest.mark.asyncio
  async def test_re_arms_a_swept_row_far_enough_out_that_the_next_tick_cannot_claim_it(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await stuck_row(session, tenant, attempts=0)
    p_now = utcnow()
    await sweep(session, p_now)
    assert delivery_id not in await claimed_ids(session, 100, p_now + timedelta(seconds=59))

  @pytest.mark.asyncio
  async def test_picks_the_backoff_step_for_the_attempt_it_just_charged(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await stuck_row(session, tenant, attempts=3)
    p_now = utcnow()
    await sweep(session, p_now)
    row = await delivery_row(session, delivery_id)
    assert (row.attempts, row.next_attempt_at) == (4, p_now + timedelta(seconds=BACKOFF[3]))

  @pytest.mark.asyncio
  async def test_clamps_to_the_last_backoff_step(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await stuck_row(session, tenant, attempts=4)
    p_now = utcnow()
    await sweep(session, p_now, backoff=[60, 300])
    row = await delivery_row(session, delivery_id)
    assert (row.attempts, row.next_attempt_at) == (5, p_now + timedelta(seconds=300))

  @pytest.mark.asyncio
  async def test_lands_a_row_at_the_cap_on_the_same_dead_state_the_normal_path_produces(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await stuck_row(session, tenant, attempts=MAX_ATTEMPTS - 1)
    await session.execute(text("UPDATE webhook_deliveries SET response_status = 503 WHERE id = :id"), {"id": delivery_id})
    await set_updated_at(session, delivery_id, utcnow() - timedelta(seconds=600))
    await sweep(session)
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.attempts, row.error, row.response_status) == ("dead", MAX_ATTEMPTS, "attempts_exhausted:in_flight_timeout", 503)

  @pytest.mark.asyncio
  async def test_does_not_retry_a_recovered_at_cap_row_forever(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await stuck_row(session, tenant, attempts=MAX_ATTEMPTS - 1)
    await sweep(session)
    assert await status_of(session, delivery_id) == "dead"
    assert delivery_id not in await claimed_ids(session, 100)

  @pytest.mark.asyncio
  async def test_a_second_sweep_over_the_same_rows_does_not_trip_the_immutability_trigger(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await stuck_row(session, tenant, attempts=MAX_ATTEMPTS - 1)
    await sweep(session)
    await sweep(session)
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.attempts) == ("dead", MAX_ATTEMPTS)

  @pytest.mark.asyncio
  async def test_leaves_a_row_a_live_cycle_is_still_working_through_alone(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id)
    delivery_id = await insert_delivery(session, tenant.company_id, webhook_id, status="in_flight", attempts=2)
    returned = await sweep(session)
    assert delivery_id not in [r.id for r in returned]
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.attempts) == ("in_flight", 2)

  @pytest.mark.asyncio
  async def test_never_touches_terminal_rows_however_old(self, session: AsyncSession, tenant: Tenant) -> None:
    delivered = await stuck_row(session, tenant, attempts=1, status="delivered", age_s=6000)
    dead = await stuck_row(session, tenant, attempts=MAX_ATTEMPTS, status="dead", age_s=6000)
    await sweep(session)
    assert ((r := await delivery_row(session, delivered)).status, r.attempts) == ("delivered", 1)
    assert ((r := await delivery_row(session, dead)).status, r.attempts) == ("dead", MAX_ATTEMPTS)

  @pytest.mark.asyncio
  async def test_rejects_a_missing_stuck_boundary_and_a_non_positive_cap(self, session: AsyncSession) -> None:
    with pytest.raises(InvalidParameterValue, match="p_stuck_before is required"):
      await recover_stuck_webhook_deliveries(session, stuck_before=None, max_attempts=MAX_ATTEMPTS, backoff=BACKOFF, now=utcnow())
    for cap in (0, None):
      with pytest.raises(InvalidParameterValue, match="p_max_attempts must be > 0"):
        await sweep(session, max_attempts=cap)

  @pytest.mark.asyncio
  async def test_rejects_a_missing_or_non_positive_backoff_schedule(self, session: AsyncSession) -> None:
    for backoff in (None, [], [60, 0], [60, -5]):
      with pytest.raises(InvalidParameterValue, match="p_backoff"):
        await sweep(session, backoff=backoff)


class TestTouchInFlightDbBehaviour:
  @pytest.mark.asyncio
  async def test_re_stamps_updated_at_on_a_no_op_status_write_pulling_the_row_out_of_the_sweep_window(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await stuck_row(session, tenant, attempts=1)
    assert await _touch_in_flight(session, delivery_id) is True
    assert utcnow() - (await delivery_row(session, delivery_id)).updated_at < timedelta(seconds=60)
    assert delivery_id not in [r.id for r in await sweep(session)]
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.attempts) == ("in_flight", 1)

  @pytest.mark.asyncio
  async def test_matches_no_row_on_a_terminal_delivery(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await stuck_row(session, tenant, attempts=1, status="delivered")
    assert await _touch_in_flight(session, delivery_id) is False
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.attempts) == ("delivered", 1)
