"""GET /reminders/pending-batch and /reminders/invoice-imported (Fortknox-only: Accounted's usePendingReminderBatch and
SendReminderDialog read the tables through supabase-js)."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.fixtures.pg import insert_company
from api.tests.invoicing.conftest import insert_invoice, set_role
from api.tests.invoicing.reminders_world import ReminderWorld
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> ReminderWorld:
  unused = uuid4()
  return ReminderWorld(session, company, user.id, unused, unused, "")


def _item(invoice_id: UUID) -> dict[str, Any]:
  return {"kind": "reminder", "invoice_id": str(invoice_id), "level": 1, "remaining_amount": 1250.5}


class TestPendingBatch:
  async def test_answers_a_viewer_the_batch_with_the_items_still_in_it(self, client: httpx.AsyncClient, world: ReminderWorld, user: User) -> None:
    kept, removed = [await world.another(n, delivered=False, customer_id=None) for n in ("F-1", "F-2")]
    batch = await world.operation(params={"items": [_item(kept), _item(removed)]})
    await world.run(
      """INSERT INTO collection_batch_removals (company_id, pending_operation_id, invoice_id, kind, removed_by)
         VALUES (:c, CAST(:o AS uuid), :i, 'reminder', :u)""",
      c=world.company,
      o=batch,
      i=removed,
      u=world.user,
    )
    await set_role(world.session, world.company, user.id, "viewer")
    res = await client.get("/reminders/pending-batch")
    assert (res.status_code, res.json()) == (200, {"data": {"id": batch, "items": [_item(kept)]}})

  async def test_answers_null_when_only_another_company_has_one(self, client: httpx.AsyncClient, world: ReminderWorld, user: User) -> None:
    other = await insert_company(world.session, user.id, name="Annan AB")
    await world.operation(company_id=other, params={"items": [_item(uuid4())]})
    assert (await client.get("/reminders/pending-batch")).json() == {"data": None}

  async def test_answers_null_when_the_removals_cannot_be_read(self, client: httpx.AsyncClient, world: ReminderWorld) -> None:
    await world.operation(params={"items": [_item(uuid4())]})
    await world.run("ALTER TABLE collection_batch_removals RENAME TO collection_batch_removals_hidden")
    res = await client.get("/reminders/pending-batch")
    assert (res.status_code, res.json()) == (200, {"data": None})


class TestInvoiceImported:
  async def _import(self, world: ReminderWorld, company: UUID, invoice: UUID, resource: str = "salesInvoices") -> None:
    await world.run(
      """INSERT INTO migration_source_records (company_id, user_id, provider, account_key, resource, source_id, target_id)
         VALUES (:c, :u, 'fortnox', '1', :r, :s, :i)""",
      c=company,
      u=world.user,
      r=resource,
      s=str(invoice),
      i=invoice,
    )

  async def test_answers_whether_the_invoice_came_from_another_system(self, client: httpx.AsyncClient, world: ReminderWorld, user: User) -> None:
    own, imported = [await world.another(n, delivered=False, customer_id=None) for n in ("F-1", "F-2")]
    other = await insert_company(world.session, user.id, name="Annan AB")
    foreign = await insert_invoice(world.session, other, user.id, invoice_number="F-3")
    await self._import(world, world.company, imported)
    await self._import(world, world.company, own, "supplierInvoices")
    await self._import(world, other, foreign)
    for invoice, expected in ((own, False), (imported, True), (foreign, False)):
      res = await client.get(f"/reminders/invoice-imported?invoice_id={invoice}")
      assert (res.status_code, res.json()) == (200, {"data": {"imported": expected}})

  async def test_returns_400_for_an_id_that_is_not_one(self, client: httpx.AsyncClient, world: ReminderWorld) -> None:
    assert (await client.get("/reminders/invoice-imported?invoice_id=nej")).status_code == 400
