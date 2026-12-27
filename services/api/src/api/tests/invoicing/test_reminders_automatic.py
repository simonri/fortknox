"""Port of src/lib/reminders/__tests__/automatic.test.ts over the real database."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.collections_rows import read_row
from api.invoices.reminders_automatic import clean_batch_streak, load_automatic_reminder_state, set_automatic_reminders
from api.models.user import User
from api.tests.fixtures.pg import as_user
from api.tests.invoicing.reminders_world import ReminderWorld, create_reminder_world
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 20, 9, tzinfo=UTC)
CHANGED, PAID = [{"reason": "changed"}], [{"reason": "paid"}]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> ReminderWorld:
  return await create_reminder_world(session, company, user.id)


async def batch(
  world: ReminderWorld, day: int, status: str = "committed", *, items: int = 2, sent: int = 2, skipped: list[Any] | None = None, removed: bool = False
) -> None:
  """A decided batch as the commit leaves it, staged that day of December 2026."""
  operation = uuid4()
  result = None if status == "rejected" else {"sent_count": sent, "skipped": skipped or []}
  await world.run(
    """INSERT INTO pending_operations (id, company_id, user_id, operation_type, status, title, params, preview_data, result_data, created_at)
       VALUES (:id, :c, :u, 'reminder_daily_batch', :status, 'Påminnelser', jsonb_build_object('batch_date', CAST(:at AS date)),
               jsonb_build_object('item_count', CAST(:items AS int)), CAST(:result AS jsonb), :at)""",
    id=operation,
    c=world.company,
    u=world.user,
    status=status,
    items=items,
    result=json.dumps(result),
    at=datetime(2026, 12, day, 6, tzinfo=UTC),
  )
  if removed:
    await world.run(
      """INSERT INTO collection_batch_removals (company_id, pending_operation_id, invoice_id, kind, removed_by)
         VALUES (:c, :o, :i, 'reminder', :u)""",
      c=world.company,
      o=operation,
      i=world.invoice,
      u=world.user,
    )


async def three_clean(world: ReminderWorld) -> None:
  for day in (1, 2, 3):
    await batch(world, day)


async def streak(world: ReminderWorld) -> int:
  return await clean_batch_streak(world.session, world.company)


async def automatic(world: ReminderWorld) -> tuple[str | None, str | None]:
  row = await read_row(world.session, "SELECT reminders_automatic_at, reminders_automatic_by FROM company_settings WHERE company_id = :c", c=world.company)
  assert row is not None
  return row["reminders_automatic_at"], row["reminders_automatic_by"]


class TestCleanBatchStreak:
  async def test_counts_the_newest_batches_in_a_row_approved_without_anything_taken_out(self, world: ReminderWorld) -> None:
    await three_clean(world)
    assert await streak(world) == 3
    await batch(world, 4, removed=True)
    assert await streak(world) == 0
    await batch(world, 5)
    assert await streak(world) == 1

  async def test_breaks_at_a_rejected_batch_and_is_nothing_without_batches(self, world: ReminderWorld) -> None:
    assert await streak(world) == 0
    await batch(world, 1)
    await batch(world, 2, "rejected", items=1)
    assert await streak(world) == 0
    await batch(world, 3)
    assert await streak(world) == 1

  async def test_counts_only_batches_staged_since_reminders_were_last_turned_on(self, world: ReminderWorld) -> None:
    await three_clean(world)
    await world.settings(reminders_enabled_at=datetime(2026, 12, 2, 12, tzinfo=UTC))
    assert await streak(world) == 1
    # Reminders off: no streak at all.
    await world.settings(send_invoice_reminders=False, reminders_enabled_at=None)
    assert await streak(world) == 0

  async def test_breaks_at_a_batch_that_sent_nothing_or_found_an_approved_reminder_changed_at_the_send(self, world: ReminderWorld) -> None:
    await batch(world, 1, sent=0, skipped=PAID)
    await batch(world, 2)
    assert await streak(world) == 1
    # A payment that arrived before the send is not a change to the batch.
    await batch(world, 3, sent=1, skipped=PAID)
    assert await streak(world) == 2
    await batch(world, 4, sent=1, skipped=CHANGED)
    assert await streak(world) == 0

  async def test_passes_over_a_batch_that_only_listed_invoices_whatever_became_of_it(self, world: ReminderWorld) -> None:
    for day, status, items in ((1, "committed", 2), (2, "committed", 0), (3, "committed", 2), (4, "rejected", 0), (5, "committed", 2)):
      await batch(world, day, status, items=items, sent=items)
    assert await streak(world) == 3


class TestState:
  async def test_reads_whether_it_is_on_and_whether_it_may_be_offered(self, world: ReminderWorld) -> None:
    await three_clean(world)
    assert await load_automatic_reminder_state(world.session, world.company) == {"on": False, "since": None, "eligible": True, "cleanStreak": 3}


class TestSet:
  async def change(self, world: ReminderWorld, enabled: bool) -> Any:
    """As the route does: from the administrator's own session."""
    async with as_user(world.session, world.user, world.company):
      outcome = await set_automatic_reminders(world.session, company_id=world.company, enabled=enabled, user_id=world.user, now=NOW)
      assert (await world.session.execute(text("SELECT current_setting('app.user_id', true)"))).scalar_one() == str(world.user)
    return outcome

  async def test_turns_it_on_after_three_clean_batches_as_the_person(self, world: ReminderWorld) -> None:
    await three_clean(world)
    outcome = await self.change(world, True)
    assert outcome["ok"] is True
    since, by = await automatic(world)
    assert since is not None
    assert (datetime.fromisoformat(since), by) == (NOW, str(world.user))
    assert outcome["state"] == {"on": True, "since": since, "eligible": True, "cleanStreak": 3}

  async def test_refuses_before_three_clean_batches_or_while_reminders_are_off(self, world: ReminderWorld) -> None:
    await batch(world, 1)
    await batch(world, 2)
    assert await self.change(world, True) == {"ok": False, "code": "REMINDERS_AUTOMATIC_NOT_YET"}
    await batch(world, 3)
    await world.settings(send_invoice_reminders=False)
    assert await self.change(world, True) == {"ok": False, "code": "REMINDERS_OFF"}
    assert await automatic(world) == (None, None)

  async def test_turns_it_off_whatever_the_batches_say(self, world: ReminderWorld) -> None:
    await world.run(
      "UPDATE company_settings SET reminders_automatic_at = :at, reminders_automatic_by = :u WHERE company_id = :c",
      at=NOW - timedelta(days=1),
      u=world.user,
      c=world.company,
    )
    assert (await automatic(world))[1] == str(world.user)
    outcome = await self.change(world, False)
    assert (outcome["ok"], outcome["state"]["on"]) == (True, False)
    assert await automatic(world) == (None, None)
