"""Port of src/extensions/general/invoice-inbox/__tests__/never-checked.test.ts (7 cases, new at f55bc8614): GET /items and
GET /items/:id check the bank for items it was never checked for (bank_match_checked_at null, or a key of older rules):
the list after its answer, a bounded batch; the detail at once, for the one item opened.

The TS caught next/server `after`; here the work after the answer is the worker job
supplier_invoices.inbox_check_never_checked on the request's job queue, which these cases record. Two Python-only cases
run the actor and the in-process path without a queue."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent import service as agent_service
from api.documents.inbox_bank_match import BANK_MATCH_RULES_VERSION
from api.models.user import User
from api.supplier_invoices import jobs, upload_and_extract
from api.supplier_invoices.inbox_common import CHECK_NEVER_CHECKED_ACTOR
from api.tests.banking.conftest import insert_document, insert_inbox_item, insert_transaction, replica
from api.tests.purchasing.conftest import cron_session, fetch_row
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

__all__ = ["cron_session"]

CHECKED = datetime(2026, 10, 1, tzinfo=UTC)
OLDER_KEY = "v1:0000abcd"
CURRENT_KEY = f"v1:0000abcd-r{BANK_MATCH_RULES_VERSION}"


class Queue:
  """The request's JobQueueManager and checkNeverCheckedInboxItems as vi.fn()s, in the order they were called."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.jobs: list[tuple[str, dict[str, Any]]] = []
    self.checks: list[tuple[str, list[str]]] = []
    self.checked: list[str] = []
    self.on_check: Any = None

    async def check(_session: Any, company_id: Any, item_ids: list[str], _log: Any = None) -> list[str]:
      self.checks.append((str(company_id), list(item_ids)))
      if self.on_check is not None:
        await self.on_check()
      return self.checked

    monkeypatch.setattr(agent_service, "check_never_checked_inbox_items", check)
    monkeypatch.setattr(upload_and_extract, "_after_commit_queue", lambda: self)

  def enqueue_job(self, actor: str, job: dict[str, Any]) -> None:
    self.jobs.append((actor, job))


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Queue:
  return Queue(monkeypatch)


async def unchecked(session: AsyncSession, company: UUID, user: User, day: int = 1, **columns: Any) -> str:
  """An open item with a document, never checked unless the case says otherwise."""
  document = await insert_document(session, company, user.id)
  reading = json.dumps({"documentKind": "receipt", "totals": {"total": 83}})
  async with replica(session):
    return str(
      await insert_inbox_item(session, company, user.id, document_id=document, extracted_data=reading, created_at=datetime(2026, 9, day, tzinfo=UTC), **columns)
    )


async def read_list(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  ctx, _, _ = make_ctx(session, company, user.id)
  response = await route("GET", "/items")(make_request("GET", "/items"), ctx)
  assert response.status_code == 200
  return body_of(response)["data"]


async def read_item(session: AsyncSession, company: UUID, user: User, item_id: str) -> dict[str, Any]:
  ctx, _, _ = make_ctx(session, company, user.id)
  response = await route("GET", "/items/:id")(make_request("GET", f"/items/{item_id}", query={"_id": item_id}), ctx)
  assert response.status_code == 200
  return body_of(response)["data"]


class TestListNeverChecked:
  async def test_answers_first_then_checks_the_newest_few_after_the_answer(self, session: AsyncSession, company: UUID, user: User, queue: Queue) -> None:
    ids = [await unchecked(session, company, user, day=i + 1) for i in range(8)]
    assert len((await read_list(session, company, user))["items"]) == 8
    # Not yet: the check runs after the answer, off the request.
    assert queue.checks == []
    assert queue.jobs == [(CHECK_NEVER_CHECKED_ACTOR, {"companyId": str(company), "itemIds": ids[:2:-1]})]

  async def test_schedules_nothing_when_every_item_was_checked(self, session: AsyncSession, company: UUID, user: User, queue: Queue) -> None:
    await unchecked(session, company, user, bank_match_checked_at=CHECKED)
    await read_list(session, company, user)
    assert (queue.jobs, queue.checks) == ([], [])

  async def test_schedules_nothing_when_a_check_landed_just_now(self, session: AsyncSession, company: UUID, user: User, queue: Queue) -> None:
    await unchecked(session, company, user, day=1)
    await unchecked(session, company, user, day=2, bank_match_checked_at=datetime.now(UTC) - timedelta(seconds=1))
    await read_list(session, company, user)
    assert (queue.jobs, queue.checks) == ([], [])

  async def test_the_backlog_items_checked_only_under_older_rules_are_checked_again_in_the_same_batch(
    self, session: AsyncSession, company: UUID, user: User, queue: Queue
  ) -> None:
    older = await unchecked(session, company, user, day=1, bank_match_checked_at=CHECKED, bank_match_source_key=OLDER_KEY)
    await unchecked(session, company, user, day=2, bank_match_checked_at=CHECKED, bank_match_source_key=CURRENT_KEY)
    await read_list(session, company, user)
    assert [job["itemIds"] for _, job in queue.jobs] == [[older]]

  async def test_reads_bank_match_checked_at_with_the_list(self, session: AsyncSession, company: UUID, user: User, queue: Queue) -> None:
    await unchecked(session, company, user, bank_match_checked_at=CHECKED)
    [only] = (await read_list(session, company, user))["items"]
    assert only["bank_match_checked_at"].startswith("2026-10-01")

  async def test_without_a_queue_the_check_runs_in_process_after_the_answer_was_built(
    self, session: AsyncSession, company: UUID, user: User, queue: Queue, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(upload_and_extract, "_after_commit_queue", lambda: None)
    item_id = await unchecked(session, company, user)

    async def stamp() -> None:
      await session.execute(text("UPDATE invoice_inbox_items SET bank_match_checked_at = now() WHERE id = :id"), {"id": item_id})

    queue.on_check = stamp
    [only] = (await read_list(session, company, user))["items"]
    assert queue.checks == [(str(company), [item_id])]
    assert only["bank_match_checked_at"] is None


class TestDetailNeverChecked:
  async def test_is_checked_before_the_bank_match_is_read_and_the_fresh_answer_is_what_the_read_sees(
    self, session: AsyncSession, company: UUID, user: User, queue: Queue
  ) -> None:
    item_id = await unchecked(session, company, user)
    queue.checked = [item_id]

    async def nothing_found() -> None:
      await session.execute(
        text("UPDATE invoice_inbox_items SET bank_match_checked_at = '2026-10-19T10:00:00Z', bank_match_source_key = 'v1:x' WHERE id = :id"), {"id": item_id}
      )

    queue.on_check = nothing_found
    data = await read_item(session, company, user, item_id)
    assert queue.checks == [(str(company), [item_id])]
    assert data["bank_match_checked_at"].startswith("2026-10-19T10:00:00")
    assert data["bank_match"] is None

  async def test_an_item_checked_only_under_older_rules_is_checked_again_when_opened(
    self, session: AsyncSession, company: UUID, user: User, queue: Queue
  ) -> None:
    item_id = await unchecked(session, company, user, bank_match_checked_at=CHECKED, bank_match_source_key=OLDER_KEY)
    queue.checked = [item_id]

    async def rechecked() -> None:
      await session.execute(text("UPDATE invoice_inbox_items SET bank_match_source_key = :k WHERE id = :id"), {"k": CURRENT_KEY, "id": item_id})

    queue.on_check = rechecked
    data = await read_item(session, company, user, item_id)
    assert queue.checks == [(str(company), [item_id])]
    assert (data["bank_match_source_key"], data["bank_match"]) == (CURRENT_KEY, None)

  async def test_checks_nothing_for_an_item_checked_before_or_one_that_is_not_open(
    self, session: AsyncSession, company: UUID, user: User, queue: Queue
  ) -> None:
    await read_item(session, company, user, await unchecked(session, company, user, bank_match_checked_at=CHECKED))
    await read_item(session, company, user, await unchecked(session, company, user, created_journal_entry_id=uuid4()))
    assert queue.checks == []


class TestCheckActor:
  async def test_the_job_claims_the_item_and_writes_the_proposal(self, session: AsyncSession, company: UUID, user: User, cron_session: None) -> None:
    from datetime import date

    reading = {
      "documentKind": "receipt",
      "supplier": {"name": "Clas Ohlson"},
      "invoice": {"invoiceDate": "2026-09-10", "currency": "SEK"},
      "totals": {"total": 499},
    }
    tx_id = await insert_transaction(session, company, user.id, amount=-499, tx_date=date(2026, 9, 12), merchant_name="CLAS OHLSON", description="Kortköp")
    item_id = await insert_inbox_item(
      session, company, user.id, document_id=await insert_document(session, company, user.id), extracted_data=json.dumps(reading)
    )
    await jobs.supplier_invoices_inbox_check_never_checked.__wrapped__({"companyId": str(company), "itemIds": [str(item_id)]})
    row = await fetch_row(session, "invoice_inbox_items", item_id)
    assert row is not None
    assert row["bank_match_transaction_id"] == tx_id
    assert row["bank_match_checked_at"] is not None
