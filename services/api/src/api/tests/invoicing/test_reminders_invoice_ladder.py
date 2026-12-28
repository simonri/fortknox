"""Port of src/lib/reminders/__tests__/invoice-ladder.test.ts; the facts are the database's."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.invoices.reminders_invoice_ladder import ladder_follows, load_invoice_reminder_ladder
from api.invoices.reminders_policy import ReminderHistoryEntry, ReminderInvoiceFacts, ReminderLevel
from api.models.user import User
from api.tests.invoicing.reminders_world import NOW, ReminderWorld, create_reminder_world
from sqlalchemy.ext.asyncio import AsyncSession

ENABLED_AT = "2026-11-01T08:00:00+00:00"
FACTS = ReminderInvoiceFacts(
  kind="invoice",
  status="sent",
  invoice_date="2026-11-20",
  due_date="2026-12-20",
  remaining=Decimal(1000),
  credited=False,
  delivery="delivered",
  imported=False,
  autogiro=False,
  recipient="kund@example.se",
  customer_excluded=False,
  with_collections=False,
)


def sent(level: ReminderLevel, on: str) -> ReminderHistoryEntry:
  return ReminderHistoryEntry(level=level, status="sent", sent_on=on, provider_status=None, response_type=None, legacy=False)


def follows(*history: ReminderHistoryEntry, enabled_at: str | None = ENABLED_AT, **facts: Any) -> bool:
  return ladder_follows(today="2026-12-17", schedule=(15, 30, 45), enabled_at=enabled_at, invoice=replace(FACTS, **facts), history=history)


class TestLadderFollows:
  def test_follows_an_invoice_of_our_own_dated_after_the_turn_on_before_it_is_even_due(self) -> None:
    assert follows()

  def test_follows_an_overdue_invoice_already_on_the_ladder_whose_next_level_waits_for_its_day(self) -> None:
    assert follows(sent(1, "2026-11-16"), status="overdue", invoice_date="2026-10-01", due_date="2026-11-01")

  @pytest.mark.parametrize(
    "stopped",
    [
      {"invoice_date": "2026-10-20"},  # dated before the turn-on
      {"imported": True},
      {"delivery": "no_history"},  # registered, never sent from Fortknox
      {"delivery": "not_delivered"},
      {"customer_excluded": True},
      {"recipient": None},
      {"with_collections": True},
      {"remaining": Decimal(0)},
      {"enabled_at": None},
    ],
    ids=str,
  )
  def test_does_not_follow_what_the_policy_leaves_to_a_person_or_stops(self, stopped: dict[str, Any]) -> None:
    assert not follows(**stopped)

  def test_does_not_follow_an_invoice_that_has_had_all_three_reminders(self) -> None:
    history = (sent(1, "2026-10-16"), sent(2, "2026-10-31"), sent(3, "2026-11-15"))
    assert not follows(*history, status="overdue", invoice_date="2026-09-01", due_date="2026-10-01")


@pytest.mark.asyncio
class TestLoadInvoiceReminderLadder:
  async def test_answers_the_companys_days_and_that_the_ladder_follows_the_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    world = await create_reminder_world(session, company, user.id)
    await world.settings(reminder_days_level_1=10, reminder_days_level_2=20, reminder_days_level_3=30)
    assert await load_invoice_reminder_ladder(session, company, world.invoice, now=NOW, sending_enabled=True) == {
      "on": True,
      "follows": True,
      "days": [10, 20, 30],
    }
    before = await world.another("F-1", invoice_date=date(2026, 10, 1))
    assert (await load_invoice_reminder_ladder(session, company, before, now=NOW, sending_enabled=True))["follows"] is False

  async def test_follows_nothing_while_reminders_are_off_product_wide_or_for_the_company_or_for_an_inactive_company(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    world: ReminderWorld = await create_reminder_world(session, company, user.id)

    async def place(sending_enabled: bool = True) -> tuple[bool, bool]:
      ladder = await load_invoice_reminder_ladder(session, company, world.invoice, now=NOW, sending_enabled=sending_enabled)
      return ladder["on"], ladder["follows"]

    assert await place() == (True, True)
    assert await place(sending_enabled=False) == (False, False)
    await world.settings(send_invoice_reminders=False)
    assert await place() == (False, False)
    await world.settings(send_invoice_reminders=True)
    await world.set("companies", world.company, archived_at=NOW)
    assert await place() == (True, False)
