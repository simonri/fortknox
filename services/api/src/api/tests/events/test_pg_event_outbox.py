"""Port of tests/pg/event-outbox.pg.test.ts (20261017120000_event_outbox, 20261017120100_event_outbox_functions).

enqueue_event writes the event and one delivery per consumer; claim_event_deliveries leases due deliveries (SKIP LOCKED),
claims an expired lease again and never a done or dead one; a finish needs the claim's attempt; one consumer's failure
holds back nobody else; repeated failure ends in dead; prune_event_outbox keeps owed work and deletes by retention;
event_outbox_shadow_counts is the shadow reconciliation.

The four RPCs are Python here (api.events.repository, db_objects python_service); prune_event_outbox and
event_outbox_shadow_counts stay SQL. Each case runs in the `session` fixture's transaction, which starts by emptying
the outbox as the TS's beforeEach did. The SKIP LOCKED case needs two transactions that really hold locks, so it runs
in a scratch database (api.tests.fixtures.scratch). Inside the one transaction now() never moves, so the counts are read
up to clock_timestamp(): their default p_until of now() would leave out the rows the transaction wrote at now().

Dropped (PLAN 4.1 step 4, DECISIONS 2026-11-15 platform.tests.01): the three "event outbox access" cases (RLS on with no
policy; a signed-in member refused reading, writing or enqueueing; the anon role refused). Fortknox has no client
database roles and no RLS, and the enqueue/claim RPCs are Python services no route exposes.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.events import repository
from api.events.repository import ClaimedDelivery, InvalidParameterValue
from api.tests.events.conftest import Tenant
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine


@pytest_asyncio.fixture(autouse=True)
async def _empty_outbox(session: AsyncSession) -> AsyncIterator[None]:
  # Cascades to event_deliveries.
  await session.execute(text("DELETE FROM event_outbox"))
  yield


async def enqueue(
  session: AsyncSession,
  consumers: list[str],
  *,
  event_type: str = "invoice.created",
  company_id: UUID | None = None,
  payload: dict[str, Any] | None = None,
  dedupe_key: str | None = None,
  inline: dict[str, str] | None = None,
) -> int | None:
  return await repository.enqueue_event(
    session,
    event_type=event_type,
    company_id=company_id,
    payload=payload if payload is not None else {"n": 1},
    consumer_ids=consumers,
    dedupe_key=dedupe_key,
    inline_results=inline,
  )


async def claim(session: AsyncSession, limit: int = 100, lease_seconds: int = 60, max_attempts: int = 8) -> list[ClaimedDelivery]:
  return await repository.claim_event_deliveries(session, limit=limit, lease_seconds=lease_seconds, max_attempts=max_attempts)


async def complete(session: AsyncSession, rows: list[ClaimedDelivery]) -> int:
  return await repository.complete_event_deliveries(session, [r.outbox_id for r in rows], [r.consumer_id for r in rows], [r.attempts for r in rows])


async def fail(session: AsyncSession, outbox_id: int, consumer_id: str, attempt: int, error: str, retry_after_seconds: int = 60, max_attempts: int = 8) -> str:
  return await repository.fail_event_delivery(
    session, outbox_id=outbox_id, consumer_id=consumer_id, attempt=attempt, error=error, retry_after_seconds=retry_after_seconds, max_attempts=max_attempts
  )


async def deliveries(session: AsyncSession, outbox_id: int) -> list[dict[str, Any]]:
  rows = await session.execute(
    text(
      "SELECT consumer_id, status, attempts, lease_until, last_error, inline_result, done_at FROM event_deliveries WHERE outbox_id = :o ORDER BY consumer_id"
    ),
    {"o": outbox_id},
  )
  return [dict(r._mapping) for r in rows]


async def expire_leases(session: AsyncSession, outbox_id: int) -> None:
  """Let every lease (or backoff) of the event's deliveries run out."""
  await session.execute(
    text("UPDATE event_deliveries SET lease_until = now() - interval '1 second' WHERE outbox_id = :o AND lease_until IS NOT NULL"), {"o": outbox_id}
  )


async def age_event(session: AsyncSession, outbox_id: int, days: int) -> None:
  await session.execute(text("UPDATE event_outbox SET created_at = now() - make_interval(days => :d) WHERE id = :o"), {"o": outbox_id, "d": days})


async def set_status(session: AsyncSession, outbox_id: int, consumer_id: str, status: str) -> None:
  await session.execute(
    text(
      "UPDATE event_deliveries SET status = :s, done_at = CASE WHEN :s = 'done' THEN now() ELSE NULL END, lease_until = NULL "  # noqa: ISC002
      "WHERE outbox_id = :o AND consumer_id = :k"
    ),
    {"o": outbox_id, "k": consumer_id, "s": status},
  )


async def outbox_ids(session: AsyncSession) -> list[int]:
  return [r.id for r in await session.execute(text("SELECT id FROM event_outbox ORDER BY id"))]


class TestEnqueueEvent:
  @pytest.mark.asyncio
  async def test_writes_the_event_and_exactly_one_delivery_per_consumer_with_the_inline_results(self, session: AsyncSession, tenant: Tenant) -> None:
    payload = {"companyId": str(tenant.company_id), "userId": str(uuid4()), "invoice": {"id": str(uuid4()), "total": 1250}}

    outbox_id = await enqueue(
      session,
      ["webhooks", "ext:stripe", "webhooks"],
      company_id=tenant.company_id,
      payload=payload,
      inline={"webhooks": "ok", "ext:stripe": "not_subscribed"},
    )
    assert outbox_id is not None

    events = await session.execute(text("SELECT company_id, event_type, payload, dedupe_key FROM event_outbox WHERE id = :o"), {"o": outbox_id})
    assert [dict(r._mapping) for r in events] == [{"company_id": tenant.company_id, "event_type": "invoice.created", "payload": payload, "dedupe_key": None}]

    rows = await deliveries(session, outbox_id)
    assert [(r["consumer_id"], r["status"], r["attempts"], r["inline_result"], r["lease_until"]) for r in rows] == [
      ("ext:stripe", "pending", 0, "not_subscribed", None),
      ("webhooks", "pending", 0, "ok", None),
    ]

  @pytest.mark.asyncio
  async def test_writes_nothing_without_consumers_and_nothing_again_for_a_dedupe_key_already_there(self, session: AsyncSession) -> None:
    assert await enqueue(session, []) is None
    assert await outbox_ids(session) == []

    first = await enqueue(session, ["webhooks"], dedupe_key="journal_entry.committed:e1")
    second = await enqueue(session, ["webhooks", "attest-notify"], dedupe_key="journal_entry.committed:e1")
    assert first is not None
    assert second is None
    assert await outbox_ids(session) == [first]
    assert [r["consumer_id"] for r in await deliveries(session, first)] == ["webhooks"]

  @pytest.mark.asyncio
  async def test_keeps_the_event_when_its_company_id_is_not_a_company(self, session: AsyncSession) -> None:
    outbox_id = await enqueue(session, ["webhooks"], company_id=uuid4())
    assert outbox_id is not None
    assert (await session.execute(text("SELECT company_id FROM event_outbox WHERE id = :o"), {"o": outbox_id})).all() == [(None,)]
    assert len(await deliveries(session, outbox_id)) == 1

  @pytest.mark.asyncio
  async def test_goes_with_its_company_on_delete_cascade(self, session: AsyncSession) -> None:
    rows = await session.execute(text("SELECT confdeltype FROM pg_constraint WHERE conrelid = 'public.event_outbox'::regclass AND contype = 'f'"))
    assert [bytes(r.confdeltype).decode() for r in rows] == ["c"]


class TestClaimEventDeliveries:
  @pytest.mark.asyncio
  async def test_leases_a_due_delivery_once_with_its_event_an_expired_lease_is_claimed_again(self, session: AsyncSession, tenant: Tenant) -> None:
    payload = {"companyId": str(tenant.company_id), "n": 7}
    outbox_id = await enqueue(session, ["webhooks"], company_id=tenant.company_id, payload=payload)
    assert outbox_id is not None

    first, *rest = await claim(session, 10, 60)
    assert rest == []
    assert (first.outbox_id, first.consumer_id, first.attempts, first.company_id, first.event_type, first.payload) == (
      outbox_id,
      "webhooks",
      1,
      tenant.company_id,
      "invoice.created",
      payload,
    )
    assert first.lease_until is not None
    lease = first.lease_until - datetime.now(UTC)
    assert timedelta(seconds=50) < lease < timedelta(seconds=70)
    row = (await deliveries(session, outbox_id))[0]
    assert (row["status"], row["attempts"]) == ("claimed", 1)

    # Leased: nobody else gets it.
    assert await claim(session, 10, 60) == []

    # The holder died: the lease runs out and the delivery is claimed again.
    await expire_leases(session, outbox_id)
    again = await claim(session, 10, 60)
    assert [(r.outbox_id, r.consumer_id, r.attempts) for r in again] == [(outbox_id, "webhooks", 2)]

  @pytest.mark.asyncio
  async def test_never_claims_a_done_delivery_again_and_a_finish_needs_the_claims_attempt(self, session: AsyncSession) -> None:
    outbox_id = await enqueue(session, ["webhooks"])
    assert outbox_id is not None
    [first] = await claim(session)

    # The lease ran out and another dispatcher claimed it: the first one's finish lands nowhere.
    await expire_leases(session, outbox_id)
    [second] = await claim(session)
    assert second.attempts == 2
    assert await complete(session, [first]) == 0
    assert (await deliveries(session, outbox_id))[0]["status"] == "claimed"

    assert await complete(session, [second]) == 1
    [row] = await deliveries(session, outbox_id)
    assert (row["status"], row["lease_until"], row["last_error"]) == ("done", None, None)
    assert isinstance(row["done_at"], datetime)

    # Done is final, whatever its lease column says.
    await session.execute(text("UPDATE event_deliveries SET lease_until = now() - interval '1 hour' WHERE outbox_id = :o"), {"o": outbox_id})
    assert await claim(session) == []
    assert await complete(session, [second]) == 0

  @pytest.mark.asyncio
  async def test_lets_one_consumers_failure_hold_back_no_other_consumer_and_no_other_event(self, session: AsyncSession) -> None:
    outbox_id = await enqueue(session, ["webhooks", "attest-notify"])
    assert outbox_id is not None
    claimed = await claim(session)
    assert [r.consumer_id for r in claimed] == ["attest-notify", "webhooks"]
    attest = next(r for r in claimed if r.consumer_id == "attest-notify")
    webhooks = next(r for r in claimed if r.consumer_id == "webhooks")

    assert await fail(session, attest.outbox_id, attest.consumer_id, attest.attempts, "mail provider answered 503", 300) == "pending"
    assert await complete(session, [webhooks]) == 1

    rows = await deliveries(session, outbox_id)
    assert [(r["consumer_id"], r["status"], r["last_error"]) for r in rows] == [
      ("attest-notify", "pending", "mail provider answered 503"),
      ("webhooks", "done", None),
    ]
    # Backing off: not due for five minutes.
    assert rows[0]["lease_until"] > datetime.now(UTC) + timedelta(seconds=250)

    # A later event is claimed while the failed delivery waits.
    later = await enqueue(session, ["attest-notify"])
    assert [(r.outbox_id, r.consumer_id) for r in await claim(session)] == [(later, "attest-notify")]

    # Once the backoff has passed, only the failed delivery comes back.
    await expire_leases(session, outbox_id)
    assert [(r.outbox_id, r.consumer_id, r.attempts) for r in await claim(session)] == [(outbox_id, "attest-notify", 2)]

  @pytest.mark.asyncio
  async def test_ends_repeated_failure_in_dead_which_is_never_claimed_again(self, session: AsyncSession) -> None:
    outbox_id = await enqueue(session, ["agent-feedback-relay"])
    assert outbox_id is not None
    outcomes: list[str] = []
    for i in range(3):
      [row] = await claim(session, 10, 60, 3)
      assert row.attempts == i + 1
      outcomes.append(await fail(session, row.outbox_id, row.consumer_id, row.attempts, f"attempt {i + 1} failed", 0, 3))
    assert outcomes == ["pending", "pending", "dead"]
    assert await claim(session, 10, 60, 3) == []
    [row] = await deliveries(session, outbox_id)
    assert (row["status"], row["attempts"], row["lease_until"], row["last_error"]) == ("dead", 3, None, "attempt 3 failed")

    # A finish for a delivery that is no longer claimed changes nothing.
    assert await fail(session, outbox_id, "agent-feedback-relay", 3, "late", 0, 3) == "lease_lost"

  @pytest.mark.asyncio
  async def test_makes_a_delivery_dead_when_its_lease_runs_out_on_the_last_attempt(self, session: AsyncSession) -> None:
    outbox_id = await enqueue(session, ["webhooks"])
    assert outbox_id is not None
    assert len(await claim(session, 10, 60, 1)) == 1
    await expire_leases(session, outbox_id)

    assert await claim(session, 10, 60, 1) == []
    [row] = await deliveries(session, outbox_id)
    assert (row["status"], row["attempts"], row["lease_until"], row["last_error"]) == ("dead", 1, None, "lease expired on the last attempt")

  @pytest.mark.asyncio
  async def test_refuses_a_batch_size_lease_or_attempt_limit_out_of_range(self, session: AsyncSession) -> None:
    for limit, lease_seconds, max_attempts in ((0, 60, 8), (10, 1, 8), (10, 60, 0)):
      with pytest.raises(InvalidParameterValue) as raised:
        await claim(session, limit, lease_seconds, max_attempts)
      assert raised.value.sqlstate == "22023"


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "event_outbox_skip_locked") as url:
    yield url


@pytest.mark.asyncio
async def test_claim_skips_deliveries_another_claim_holds_locked_skip_locked(scratch_url: str) -> None:
  engine = create_async_engine(scratch_url)
  try:
    async with AsyncSession(engine) as setup:
      a = await enqueue(setup, ["webhooks"])
      b = await enqueue(setup, ["webhooks"])
      await setup.commit()

    async with AsyncSession(engine) as holder, AsyncSession(engine) as other:
      held = await claim(holder, 1, 60)
      assert [r.outbox_id for r in held] == [a]

      # The first claim has not committed: its row is locked and skipped, not waited for (a wait fails the timeout).
      assert [r.outbox_id for r in await asyncio.wait_for(claim(other, 10, 60), timeout=5)] == [b]
      await holder.commit()
      await other.rollback()
  finally:
    await engine.dispose()


class TestPruneEventOutbox:
  @pytest.mark.asyncio
  async def test_deletes_finished_events_after_7_days_and_dead_ones_after_30_never_owed_work(self, session: AsyncSession) -> None:
    done_old = await enqueue(session, ["webhooks"])
    done_recent = await enqueue(session, ["webhooks"])
    pending_old = await enqueue(session, ["webhooks"])
    dead_recent = await enqueue(session, ["webhooks", "attest-notify"])
    dead_old = await enqueue(session, ["webhooks", "attest-notify"])
    assert done_old and done_recent and pending_old and dead_recent and dead_old

    await set_status(session, done_old, "webhooks", "done")
    await age_event(session, done_old, 8)
    await set_status(session, done_recent, "webhooks", "done")
    await age_event(session, done_recent, 2)
    await age_event(session, pending_old, 40)
    await set_status(session, dead_recent, "webhooks", "done")
    await set_status(session, dead_recent, "attest-notify", "dead")
    await age_event(session, dead_recent, 10)
    await set_status(session, dead_old, "webhooks", "done")
    await set_status(session, dead_old, "attest-notify", "dead")
    await age_event(session, dead_old, 31)

    assert (await session.execute(text("SELECT public.prune_event_outbox()"))).scalar_one() == 2
    assert await outbox_ids(session) == [done_recent, pending_old, dead_recent]
    # Their deliveries went with them.
    left = await session.execute(text("SELECT count(*) FROM event_deliveries WHERE outbox_id = ANY(:o)"), {"o": [done_old, dead_old]})
    assert left.scalar_one() == 0


class TestEventOutboxShadowCounts:
  @pytest.mark.asyncio
  async def test_compares_what_was_enqueued_with_what_ran_inline_per_hour_consumer_and_event_type(self, session: AsyncSession) -> None:
    first = await enqueue(session, ["webhooks", "ext:stripe"], inline={"webhooks": "ok", "ext:stripe": "not_subscribed"})
    await enqueue(session, ["webhooks"], inline={"webhooks": "failed"})
    await enqueue(session, ["attest-notify"], event_type="supplier_invoice.registered", inline={"attest-notify": "ok"})
    [claimed] = [r for r in await claim(session) if r.outbox_id == first and r.consumer_id == "webhooks"]
    await complete(session, [claimed])
    assert len(await claim(session, 100, 60)) == 0

    rows = await session.execute(
      text(
        "SELECT consumer_id, event_type, enqueued::int, inline_ok::int, inline_failed::int, not_subscribed::int, done::int, open::int, dead::int "  # noqa: ISC002
        "FROM public.event_outbox_shadow_counts(now() - interval '1 hour', clock_timestamp())"
      )
    )
    assert [dict(r._mapping) for r in rows] == [
      {
        "consumer_id": "attest-notify",
        "event_type": "supplier_invoice.registered",
        "enqueued": 1,
        "inline_ok": 1,
        "inline_failed": 0,
        "not_subscribed": 0,
        "done": 0,
        "open": 1,
        "dead": 0,
      },
      {
        "consumer_id": "ext:stripe",
        "event_type": "invoice.created",
        "enqueued": 1,
        "inline_ok": 0,
        "inline_failed": 0,
        "not_subscribed": 1,
        "done": 0,
        "open": 1,
        "dead": 0,
      },
      {
        "consumer_id": "webhooks",
        "event_type": "invoice.created",
        "enqueued": 2,
        "inline_ok": 1,
        "inline_failed": 1,
        "not_subscribed": 0,
        "done": 1,
        "open": 1,
        "dead": 0,
      },
    ]
