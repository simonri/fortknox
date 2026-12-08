"""Port of tests/pg/event-outbox-async.pg.test.ts, event outbox step E3, webhooks delivered from the outbox:

- 20261018110000/110100: event_deliveries.inline_result takes 'deferred'.
- 20261018110200: webhook_deliveries.outbox_id and the unique key (webhook_id, outbox_id); the fan-out from the outbox
  inserts or ignores on it.
- 20261018110300: claim_event_deliveries answers inline_result; event_outbox_async_counts reconciles the deferred
  deliveries.

enqueue_event and claim_event_deliveries are Python here (api.events.repository); the two count functions stay SQL.
Each case runs in the `session` fixture's transaction, emptied of outbox rows first as the TS's beforeEach did, and the
rolled-back transaction also takes the webhook deliveries the TS's afterEach removed. Inside the one transaction now()
never moves, so the counts are read up to clock_timestamp() (their default p_until of now() would leave out the rows the
transaction wrote at now()), and a webhook's deliveries are listed by outbox id (they share one created_at).

Dropped (PLAN 4.1 step 4, DECISIONS 2026-11-15 platform.tests.01): "keeps its signature and stays service role only"
(claim_event_deliveries is no SQL function here, and Fortknox has no client database roles) and
"event_outbox_async_counts is service role only".
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.events import repository
from api.tests.events.conftest import Tenant
from api.tests.fixtures.pg import refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest_asyncio.fixture(autouse=True)
async def _empty_outbox(session: AsyncSession) -> AsyncIterator[None]:
  await session.execute(text("DELETE FROM event_outbox"))
  yield


async def enqueue(session: AsyncSession, consumers: list[str], inline: dict[str, str] | None, event_type: str = "invoice.sent") -> int:
  outbox_id = await repository.enqueue_event(session, event_type=event_type, company_id=None, payload={"n": 1}, consumer_ids=consumers, inline_results=inline)
  assert outbox_id is not None
  return outbox_id


async def insert_webhook(session: AsyncSession, company_id: UUID) -> UUID:
  webhook_id = uuid4()
  await session.execute(
    text(
      "INSERT INTO webhooks (id, company_id, name, event_type, webhook_url, secret, active) "  # noqa: ISC002
      "VALUES (:id, :c, 'pg-test', 'invoice.sent', 'https://example.com/hook', :s, true)"
    ),
    {"id": webhook_id, "c": company_id, "s": f"whsec_{uuid4().hex}"},
  )
  return webhook_id


async def fan_out_insert(session: AsyncSession, webhook_id: UUID, company_id: UUID, outbox_id: int | None) -> list[UUID]:
  """The fan-out's write from the outbox (api.webhooks.handler.fan_out_to_webhooks): insert or ignore on
  (webhook_id, outbox_id). Answers the ids of the rows it inserted."""
  rows = await session.execute(
    text(
      """
      INSERT INTO webhook_deliveries (webhook_id, company_id, event_type, payload, api_version, request_id, outbox_id)
      VALUES (:w, :c, 'invoice.sent', CAST(:p AS jsonb), '2026-05-12', :r, :o)
      ON CONFLICT (webhook_id, outbox_id) DO NOTHING RETURNING id
      """
    ),
    {"w": webhook_id, "c": company_id, "p": '{"n":1}', "r": f"whfan_{uuid4()}", "o": outbox_id},
  )
  return [r.id for r in rows]


async def deliveries_of(session: AsyncSession, webhook_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT outbox_id, status FROM webhook_deliveries WHERE webhook_id = :w ORDER BY outbox_id NULLS FIRST, id"), {"w": webhook_id}
  )
  return [dict(r._mapping) for r in rows]


class TestInlineResultDeferred:
  @pytest.mark.asyncio
  async def test_takes_deferred_beside_the_shadow_values_and_nothing_else(self, session: AsyncSession) -> None:
    outbox_id = await enqueue(session, ["webhooks", "attest-notify"], {"webhooks": "deferred", "attest-notify": "ok"})
    rows = await session.execute(
      text("SELECT consumer_id, inline_result FROM event_deliveries WHERE outbox_id = :o ORDER BY consumer_id"),
      {"o": outbox_id},
    )
    assert [dict(r._mapping) for r in rows] == [
      {"consumer_id": "attest-notify", "inline_result": "ok"},
      {"consumer_id": "webhooks", "inline_result": "deferred"},
    ]

    async with refused(session) as refusal:
      await enqueue(session, ["webhooks"], {"webhooks": "later"})
    assert refusal.sqlstate == "23514"

  @pytest.mark.asyncio
  async def test_has_the_widened_check_validated(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text(
          "SELECT convalidated, pg_get_constraintdef(oid) AS definition FROM pg_constraint "  # noqa: ISC002
          "WHERE conrelid = 'public.event_deliveries'::regclass AND conname = 'event_deliveries_inline_result_check'"
        )
      )
    ).all()
    assert len(rows) == 1
    assert rows[0].convalidated is True
    for value in ("ok", "failed", "not_subscribed", "deferred"):
      assert f"'{value}'" in rows[0].definition


class TestClaimWithInlineResult:
  @pytest.mark.asyncio
  async def test_answers_each_claimed_delivery_with_what_the_bus_recorded_so_the_dispatcher_runs_only_the_deferred_one(self, session: AsyncSession) -> None:
    outbox_id = await enqueue(session, ["webhooks", "attest-notify"], {"webhooks": "deferred", "attest-notify": "ok"})
    shadow_only = await enqueue(session, ["webhooks"], None)

    claimed = await repository.claim_event_deliveries(session, limit=10, lease_seconds=60, max_attempts=8)
    assert [(r.outbox_id, r.consumer_id, r.attempts, r.inline_result) for r in claimed] == [
      (outbox_id, "attest-notify", 1, "ok"),
      (outbox_id, "webhooks", 1, "deferred"),
      (shadow_only, "webhooks", 1, None),
    ]


class TestWebhookDeliveriesOutboxId:
  @pytest.mark.asyncio
  async def test_is_a_nullable_bigint_with_a_unique_index_over_webhook_id_outbox_id(self, session: AsyncSession) -> None:
    columns = await session.execute(
      text(
        "SELECT data_type, is_nullable, column_default FROM information_schema.columns "  # noqa: ISC002
        "WHERE table_schema = 'public' AND table_name = 'webhook_deliveries' AND column_name = 'outbox_id'"
      )
    )
    assert [dict(r._mapping) for r in columns] == [{"data_type": "bigint", "is_nullable": "YES", "column_default": None}]

    indexes = (
      await session.execute(text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = 'webhook_deliveries_webhook_outbox_key'"))
    ).all()
    assert len(indexes) == 1
    assert indexes[0].indexdef.startswith("CREATE UNIQUE INDEX ")
    assert indexes[0].indexdef.endswith("(webhook_id, outbox_id)")

  @pytest.mark.asyncio
  async def test_makes_a_rerun_of_the_same_outbox_delivery_insert_nothing_for_a_webhook_that_already_has_its_row(
    self, session: AsyncSession, tenant: Tenant
  ) -> None:
    company_id = tenant.company_id
    webhook_a = await insert_webhook(session, company_id)
    webhook_b = await insert_webhook(session, company_id)

    # First run: one row per webhook.
    assert len(await fan_out_insert(session, webhook_a, company_id, 9001)) == 1
    assert len(await fan_out_insert(session, webhook_b, company_id, 9001)) == 1
    # The same delivery again (a crash after the fan-out, an expired lease): nothing.
    assert await fan_out_insert(session, webhook_a, company_id, 9001) == []
    assert await fan_out_insert(session, webhook_b, company_id, 9001) == []
    # Another event for the same webhook is a new row.
    assert len(await fan_out_insert(session, webhook_a, company_id, 9002)) == 1

    assert await deliveries_of(session, webhook_a) == [{"outbox_id": 9001, "status": "pending"}, {"outbox_id": 9002, "status": "pending"}]
    assert await deliveries_of(session, webhook_b) == [{"outbox_id": 9001, "status": "pending"}]

  @pytest.mark.asyncio
  async def test_ignores_a_rerun_after_the_first_row_was_delivered_without_touching_the_immutable_row(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook = await insert_webhook(session, tenant.company_id)
    [delivery_id] = await fan_out_insert(session, webhook, tenant.company_id, 42)
    await session.execute(
      text("UPDATE webhook_deliveries SET status = 'delivered', delivered_at = now(), response_status = 200 WHERE id = :id"), {"id": delivery_id}
    )

    assert await fan_out_insert(session, webhook, tenant.company_id, 42) == []
    assert await deliveries_of(session, webhook) == [{"outbox_id": 42, "status": "delivered"}]

  @pytest.mark.asyncio
  async def test_leaves_rows_without_an_outbox_id_alone_inline_rows_never_conflict_the_same_event_may_repeat_as_before(
    self, session: AsyncSession, tenant: Tenant
  ) -> None:
    webhook = await insert_webhook(session, tenant.company_id)

    # The inline fan-out and the v1 retry and test endpoints write no outbox id.
    assert len(await fan_out_insert(session, webhook, tenant.company_id, None)) == 1
    assert len(await fan_out_insert(session, webhook, tenant.company_id, None)) == 1
    # An outbox row for the same webhook is keyed apart from them.
    assert len(await fan_out_insert(session, webhook, tenant.company_id, 7)) == 1

    assert await deliveries_of(session, webhook) == [
      {"outbox_id": None, "status": "pending"},
      {"outbox_id": None, "status": "pending"},
      {"outbox_id": 7, "status": "pending"},
    ]

  @pytest.mark.asyncio
  async def test_keeps_the_key_apart_from_the_outbox_pruning_the_event_leaves_the_delivery_and_its_outbox_id(
    self, session: AsyncSession, tenant: Tenant
  ) -> None:
    webhook = await insert_webhook(session, tenant.company_id)
    outbox_id = await enqueue(session, ["webhooks"], {"webhooks": "deferred"})
    await fan_out_insert(session, webhook, tenant.company_id, outbox_id)

    await session.execute(text("DELETE FROM event_outbox WHERE id = :o"), {"o": outbox_id})

    assert await deliveries_of(session, webhook) == [{"outbox_id": outbox_id, "status": "pending"}]


ASYNC_COUNTS = text(
  """
  SELECT consumer_id, event_type, enqueued::int, processed::int, open::int, retrying::int, dead::int,
         retried::int, max_attempts, latency_p50_seconds::text, latency_max_seconds::text, oldest_open_seconds::text
    FROM public.event_outbox_async_counts(now() - interval '1 hour', clock_timestamp())
  """
)


class TestEventOutboxAsyncCounts:
  @pytest.mark.asyncio
  async def test_counts_the_deferred_deliveries_only_per_consumer_and_event_type_processed_open_retrying_dead_latency(self, session: AsyncSession) -> None:
    done1 = await enqueue(session, ["webhooks"], {"webhooks": "deferred"})
    done2 = await enqueue(session, ["webhooks"], {"webhooks": "deferred"})
    retrying = await enqueue(session, ["webhooks"], {"webhooks": "deferred"})
    dead = await enqueue(session, ["webhooks"], {"webhooks": "deferred"})
    await enqueue(session, ["webhooks"], {"webhooks": "deferred"}, "invoice.paid")
    # Shadow deliveries (ran inline) are the shadow counts' business.
    await enqueue(session, ["webhooks", "attest-notify"], {"webhooks": "ok", "attest-notify": "ok"})

    # done1: done on the first attempt, 10 s after the event; done2: on the third, 50 s after; retrying: one failed
    # attempt, waiting; dead: gave up.
    await session.execute(
      text("UPDATE event_outbox SET created_at = now() - interval '5 minutes' WHERE id = ANY(CAST(:ids AS bigint[]))"),
      {"ids": [done1, done2, retrying, dead]},
    )
    await session.execute(
      text(
        """
        UPDATE event_deliveries d SET status = 'done', attempts = v.attempts, done_at = o.created_at + v.after
          FROM event_outbox o,
               (VALUES (CAST(:a AS bigint), 1, interval '10 seconds'), (CAST(:b AS bigint), 3, interval '50 seconds')) AS v(id, attempts, after)
         WHERE d.outbox_id = v.id AND o.id = v.id
        """
      ),
      {"a": done1, "b": done2},
    )
    await session.execute(
      text("UPDATE event_deliveries SET attempts = 1, last_error = 'deadlock detected', lease_until = now() + interval '30 seconds' WHERE outbox_id = :o"),
      {"o": retrying},
    )
    await session.execute(text("UPDATE event_deliveries SET status = 'dead', attempts = 8, last_error = 'still down' WHERE outbox_id = :o"), {"o": dead})

    rows = [dict(r._mapping) for r in await session.execute(ASYNC_COUNTS)]
    assert len(rows) == 2
    sent = next(r for r in rows if r["event_type"] == "invoice.sent")
    assert {k: sent[k] for k in sent if k != "oldest_open_seconds"} == {
      "consumer_id": "webhooks",
      "event_type": "invoice.sent",
      "enqueued": 4,
      "processed": 2,
      "open": 1,
      "retrying": 1,
      "dead": 1,
      "retried": 1,
      "max_attempts": 8,
      "latency_p50_seconds": "30.0",
      "latency_max_seconds": "50.0",
    }
    assert float(sent["oldest_open_seconds"]) >= 299
    paid = next(r for r in rows if r["event_type"] == "invoice.paid")
    assert (paid["enqueued"], paid["processed"], paid["open"], paid["retrying"], paid["latency_p50_seconds"]) == (1, 0, 1, 0, None)

  @pytest.mark.asyncio
  async def test_leaves_the_shadow_counts_as_they_were_a_deferred_delivery_is_enqueued_but_ran_nowhere_inline(self, session: AsyncSession) -> None:
    await enqueue(session, ["webhooks"], {"webhooks": "deferred"})
    rows = await session.execute(
      text(
        "SELECT enqueued::int, inline_ok::int, inline_failed::int, not_subscribed::int "  # noqa: ISC002
        "FROM public.event_outbox_shadow_counts(now() - interval '1 hour', clock_timestamp())"
      )
    )
    assert [dict(r._mapping) for r in rows] == [{"enqueued": 1, "inline_ok": 0, "inline_failed": 0, "not_subscribed": 0}]
