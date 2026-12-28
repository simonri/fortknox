"""Port of src/lib/reminders/__tests__/withdraw.test.ts over the real database."""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.reminders_withdraw import withdraw_pending_reminder_batches
from api.models.agent import PendingOperation
from api.models.user import User
from api.tests.fixtures.pg import insert_company
from api.tests.invoicing.reminders_world import NOW, ReminderWorld
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> ReminderWorld:
  unused = uuid4()
  return ReminderWorld(session, company, user.id, unused, unused, "")


async def test_rejects_the_companys_pending_reminder_batch_as_the_cron_does_for_a_company_that_turned_reminders_off(world: ReminderWorld) -> None:
  batch = await world.operation()
  # Only this company's batch, and only while it is still pending: an approval underway is never overwritten.
  other = await world.operation(company_id=await insert_company(world.session, world.user, name="Annan AB"))
  underway = await world.operation(status="committing")
  await world.run(
    """INSERT INTO pending_operations (company_id, user_id, operation_type, status, title, params)
       VALUES (:c, :u, 'collections_daily_batch', 'pending', 'Inkasso', '{}')""",
    c=world.company,
    u=world.user,
  )

  assert await withdraw_pending_reminder_batches(world.session, world.company, NOW) == 1

  rows = {row["id"]: row for row in await world.operations()}
  row = rows[batch]
  assert (row["status"], row["rejection_category"], row["result_data"]) == ("rejected", "superseded", {"auto_rejected": True, "reason": "reminders_off"})
  assert row["resolved_at"] == "2026-12-17T11:00:00+00:00"
  assert (rows[other]["status"], rows[underway]["status"]) == ("pending", "committing")
  assert await world.session.scalar(select(PendingOperation.status).where(PendingOperation.operation_type == "collections_daily_batch")) == "pending"


async def test_withdraws_nothing_when_nothing_is_pending(world: ReminderWorld) -> None:
  assert await withdraw_pending_reminder_batches(world.session, world.company, NOW) == 0


async def test_raises_when_the_write_fails_so_the_caller_can_log_it(world: ReminderWorld) -> None:
  await world.run("ALTER TABLE pending_operations RENAME TO pending_operations_hidden")
  with pytest.raises(DBAPIError, match="pending_operations"):
    await withdraw_pending_reminder_batches(world.session, world.company, NOW)
