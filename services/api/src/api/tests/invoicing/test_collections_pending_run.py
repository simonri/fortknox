"""GET /collections/pending-run (Fortknox-only: Accounted's usePendingCollectionsRun read the two tables through supabase-js)."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.invoices.collections_batch import COLLECTIONS_BATCH_TYPE
from api.invoices.collections_rows import insert_row
from api.models.agent import PendingOperation
from api.models.user import User
from api.tests.fixtures.pg import insert_company
from api.tests.invoicing.conftest import set_role
from api.tests.invoicing.reminders_world import ReminderWorld
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> ReminderWorld:
  unused = uuid4()
  return ReminderWorld(session, company, user.id, unused, unused, "")


async def _run(world: ReminderWorld, **values: Any) -> str:
  row = {"company_id": world.company, "user_id": world.user, "status": "pending", "params": {}, "preview_data": {}, "title": "Inkasso", **values}
  return str((await insert_row(world.session, PendingOperation, {**row, "operation_type": COLLECTIONS_BATCH_TYPE}))["id"])


async def test_answers_the_pending_run_with_the_invoices_taken_out_of_it(client: httpx.AsyncClient, world: ReminderWorld, user: User) -> None:
  kept, removed = [await world.another(n, delivered=False, customer_id=None) for n in ("F-1", "F-2")]
  params = {"items": [{"kind": "open", "invoice_id": str(i)} for i in (kept, removed)]}
  run = await _run(world, params=params)
  await world.run(
    """INSERT INTO collection_batch_removals (company_id, pending_operation_id, invoice_id, kind, removed_by)
       VALUES (:c, CAST(:o AS uuid), :i, 'open', :u)""",
    c=world.company,
    o=run,
    i=removed,
    u=world.user,
  )
  await set_role(world.session, world.company, user.id, "viewer")

  res = await client.get("/collections/pending-run")

  assert (res.status_code, res.headers["cache-control"]) == (200, "no-store")
  assert res.json() == {"data": {"id": run, "params": params, "removed_invoice_ids": [str(removed)]}}


async def test_answers_null_for_a_decided_run_another_company_s_and_the_reminder_batch(client: httpx.AsyncClient, world: ReminderWorld, user: User) -> None:
  other = await insert_company(world.session, user.id, name="Annan AB")
  await _run(world, company_id=other, params={"items": []})
  await _run(world, status="rejected", params={"items": []})
  await world.operation(params={"items": []})

  res = await client.get("/collections/pending-run")

  assert (res.status_code, res.json()) == (200, {"data": None})


async def test_counts_removals_that_cannot_be_read_as_none_and_an_unread_run_as_null(client: httpx.AsyncClient, world: ReminderWorld) -> None:
  run = await _run(world, params={"items": []})
  await world.run("ALTER TABLE collection_batch_removals RENAME TO collection_batch_removals_hidden")
  assert (await client.get("/collections/pending-run")).json()["data"] == {"id": run, "params": {"items": []}, "removed_invoice_ids": []}
  await world.run("ALTER TABLE pending_operations RENAME TO pending_operations_hidden")
  assert (await client.get("/collections/pending-run")).json() == {"data": None}
