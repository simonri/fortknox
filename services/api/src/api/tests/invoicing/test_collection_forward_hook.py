"""Port of src/lib/collections/__tests__/forward-hook.test.ts: one drain per company and request, however many payment rows it
writes; a new one from the next request; nothing outside a request. The TS kept the scheduled companies per process, here the
request's job queue does."""

from collections.abc import Iterator
from contextvars import Context
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices import jobs
from api.invoices.collection_forward_hook import FORWARD_DRAIN_ACTOR, schedule_collection_forward_drain
from api.invoices.collection_forwarding import ForwardDrainSummary
from api.invoices.collections_rows import insert_row, read_rows
from api.models.platform import CollectionPaymentForward
from api.models.user import User
from api.tests.invoicing.collections_world import create_case_world
from api.worker import JobQueueManager
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

A, B = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def scheduled(queue: Any) -> list[tuple[str, Any]]:
  return [(actor, args) for actor, args, _, _ in queue._enqueued_jobs]


@pytest.fixture
def queue() -> Iterator[JobQueueManager]:
  yield JobQueueManager.set()
  JobQueueManager.close()


class TestScheduleCollectionForwardDrain:
  def test_schedules_one_drain_per_company_for_a_request_that_writes_many_payment_rows(self, queue: JobQueueManager) -> None:
    for _ in range(5):
      schedule_collection_forward_drain(UUID(A))
    schedule_collection_forward_drain(B)
    assert scheduled(queue) == [(FORWARD_DRAIN_ACTOR, (A,)), (FORWARD_DRAIN_ACTOR, (B,))]

  def test_schedules_again_once_the_drain_was_sent_so_a_later_row_is_never_left_to_the_cron(self, queue: JobQueueManager) -> None:
    schedule_collection_forward_drain(A)
    queue.reset()
    schedule_collection_forward_drain(A)
    assert scheduled(queue) == [(FORWARD_DRAIN_ACTOR, (A,))]

  def test_schedules_again_when_the_earlier_drain_never_started(self, queue: JobQueueManager) -> None:
    schedule_collection_forward_drain(A)
    later = JobQueueManager.set()
    schedule_collection_forward_drain(A)
    assert scheduled(queue) == scheduled(later) == [(FORWARD_DRAIN_ACTOR, (A,))]

  def test_does_nothing_outside_a_request_or_without_a_company_and_remembers_nothing_then(self) -> None:
    # Where no queue was ever opened, and where the last one is closed.
    Context().run(schedule_collection_forward_drain, A)
    JobQueueManager.set()
    JobQueueManager.close()
    schedule_collection_forward_drain(A)
    queue = JobQueueManager.set()
    try:
      schedule_collection_forward_drain(None)
      assert scheduled(queue) == []
      schedule_collection_forward_drain(A)
      assert scheduled(queue) == [(FORWARD_DRAIN_ACTOR, (A,))]
    finally:
      JobQueueManager.close()


@pytest.mark.asyncio
class TestTheJob:
  async def test_drains_the_company_it_was_scheduled_for(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    world = await create_case_world(session, company, user.id)
    case = await world.open_case()
    await insert_row(
      session,
      CollectionPaymentForward,
      {
        "company_id": str(company),
        "case_id": case["id"],
        "kind": "payment",
        "invoice_payment_id": str(uuid4()),
        "amount": Decimal(400),
        "payment_date": "2026-10-05",
      },
    )
    maker = async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
    monkeypatch.setattr(jobs, "AsyncSessionMaker", maker)
    monkeypatch.setattr("api.invoices.collections_service_deps.collections_adapter_for", lambda _route: world.adapter)
    await jobs.drain_company_forwards(str(uuid4()))
    [row] = await read_rows(session, "SELECT status FROM collection_payment_forwards")
    assert row["status"] == "pending"
    await jobs.drain_company_forwards(str(company))
    [row] = await read_rows(session, "SELECT status, sent_amount FROM collection_payment_forwards")
    assert (row["status"], row["sent_amount"]) == ("forwarded", 400)

  async def test_a_drain_that_fails_is_left_to_the_sync_cron(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    asked: list[Any] = []

    async def fails(deps: Any, *, company_id: Any) -> ForwardDrainSummary:
      asked.append((company_id, deps.budget_ms))
      raise RuntimeError("boom")

    monkeypatch.setattr(jobs, "AsyncSessionMaker", async_sessionmaker(bind=session.bind, join_transaction_mode="create_savepoint"))
    monkeypatch.setattr(jobs, "drain_collection_forwards", fails)
    await jobs.drain_company_forwards(A)
    assert asked == [(A, 60_000)]
