"""Port of src/lib/reminders/__tests__/pending-batch.test.ts over the real database."""

from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.reminders_pending_batch import read_pending_reminder_batch
from api.models.user import User
from api.tests.fixtures.pg import insert_company
from api.tests.invoicing.reminders_world import NOW, ReminderWorld
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def item(invoice_id: UUID) -> dict[str, Any]:
  return {"kind": "reminder", "invoice_id": str(invoice_id), "level": 1, "bank": "fresh"}


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> ReminderWorld:
  unused = uuid4()
  return ReminderWorld(session, company, user.id, unused, unused, "")


async def test_answers_the_pending_batch_with_the_staged_items_less_the_removed_ones(world: ReminderWorld, user: User) -> None:
  ids = [await _invoice(world, n) for n in ("F-1", "F-2", "F-3")]
  batch = await world.operation(params={"items": [item(i) for i in ids]})
  # Neither another company's batch, nor one already decided, nor an item taken out as a collections step.
  other = await insert_company(world.session, user.id, name="Annan AB")
  await world.operation(company_id=other, params={"items": [item(ids[0])]}, created_at=NOW)
  await world.operation(status="rejected", params={"items": []}, created_at=NOW + timedelta(days=1))
  for invoice, kind in ((ids[1], "reminder"), (ids[2], "open")):
    await world.run(
      "INSERT INTO collection_batch_removals (company_id, pending_operation_id, invoice_id, kind, removed_by) VALUES (:c, CAST(:o AS uuid), :i, :k, :u)",
      c=world.company,
      o=batch,
      i=invoice,
      k=kind,
      u=world.user,
    )
  assert await read_pending_reminder_batch(world.session, world.company) == {"ok": True, "batch": {"id": batch, "items": [item(ids[0]), item(ids[2])]}}


async def test_answers_no_batch_when_none_is_pending_without_reading_removals(world: ReminderWorld) -> None:
  await _hide(world, "collection_batch_removals")
  assert await read_pending_reminder_batch(world.session, world.company) == {"ok": True, "batch": None}


async def test_answers_a_batch_with_nothing_staged_as_empty_without_reading_removals(world: ReminderWorld) -> None:
  batch = await world.operation(params={"items": []})
  await _hide(world, "collection_batch_removals")
  assert await read_pending_reminder_batch(world.session, world.company) == {"ok": True, "batch": {"id": batch, "items": []}}


async def test_fails_rather_than_counting_a_batch_whose_removals_cannot_be_read(world: ReminderWorld) -> None:
  await world.operation(params={"items": [item(uuid4())]})
  await _hide(world, "collection_batch_removals")
  read = await read_pending_reminder_batch(world.session, world.company)
  assert not read["ok"]
  assert "collection_batch_removals" in read["error"]["message"]
  await _hide(world, "pending_operations")
  read = await read_pending_reminder_batch(world.session, world.company)
  assert not read["ok"]
  assert "pending_operations" in read["error"]["message"]


async def _invoice(world: ReminderWorld, number: str) -> UUID:
  return await world.another(number, delivered=False, customer_id=None)


async def _hide(world: ReminderWorld, table: str) -> None:
  await world.run(f"ALTER TABLE {table} RENAME TO {table}_hidden")
