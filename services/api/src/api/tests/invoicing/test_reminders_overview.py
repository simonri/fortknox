"""Port of src/lib/reminders/__tests__/overview.test.ts over the real database."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices import reminders_overview
from api.invoices.reminders_overview import load_reminder_overview, load_reminder_summary
from api.models.user import User
from api.tests.invoicing.collections_world import insert_connection
from api.tests.invoicing.conftest import insert_customer
from api.tests.invoicing.reminders_world import NOW, ReminderWorld, create_reminder_world
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

OLD = {"invoice_date": date(2026, 10, 1), "due_date": date(2026, 11, 1)}


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> ReminderWorld:
  """Reminders off, and one overdue invoice of the company's own: F-1042, due 2026-11-01."""
  world = await create_reminder_world(session, company, user.id)
  await world.set("invoices", world.invoice, **OLD)
  await world.settings(send_invoice_reminders=False, reminders_enabled_at=None, reminder_days_level_1=10, reminder_days_level_2=20, reminder_days_level_3=30)
  return world


async def turn_on(world: ReminderWorld) -> None:
  await world.settings(send_invoice_reminders=True, reminders_enabled_at=datetime(2026, 12, 1, 8, tzinfo=UTC))


async def overview(world: ReminderWorld, sending_enabled: bool = True) -> dict[str, Any]:
  return {**await load_reminder_overview(world.session, world.company, now=NOW, sending_enabled=sending_enabled)}


async def summary(world: ReminderWorld, sending_enabled: bool = True) -> dict[str, Any]:
  return {**await load_reminder_summary(world.session, world.company, now=NOW, sending_enabled=sending_enabled)}


def picked(answer: dict[str, Any]) -> list[str]:
  return [p["invoice_number"] for p in answer["pickable"]]


def refuse_reads(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
  async def read(*_: Any, **__: Any) -> Any:
    raise AssertionError(f"{name} read")

  monkeypatch.setattr(reminders_overview, name, read)


class TestLoadReminderOverview:
  async def test_offers_only_the_companys_own_delivered_overdue_invoices_with_an_address_to_pick_once(self, world: ReminderWorld) -> None:
    async def customer(**columns: Any) -> UUID:
      return await insert_customer(world.session, world.company, world.user, **columns)

    await world.imported()
    own = await world.another("F-own", **OLD)
    await world.another("F-addressless", customer_id=await customer(name="Utan adress"), **OLD)
    await world.another("F-excluded", customer_id=await customer(name="Aldrig", email="a@example.se", reminders_excluded=True), **OLD)

    assert await overview(world) == {
      "available": True,
      "enabled": False,
      "enabledAt": None,
      "schedule": {"days": [10, 20, 30]},
      "collectionsConnected": False,
      "overdueCount": 4,
      "pickableTruncated": False,
      "offerableCount": 1,
      "automatic": {"on": False, "since": None, "eligible": False, "cleanStreak": 0},
      "pickable": [
        {
          "invoice_id": str(own),
          "invoice_number": "F-own",
          "customer_name": "Kund AB",
          "recipient": "kund@example.se",
          "due_date": "2026-11-01",
          "overdue_days": 46,
          "remaining_amount": Decimal(1250),
          "currency": "SEK",
        }
      ],
    }

  async def test_lists_the_longest_overdue_first(self, world: ReminderWorld) -> None:
    await world.another("F-newer", invoice_date=date(2026, 10, 5), due_date=date(2026, 11, 5))
    await world.another("F-oldest", invoice_date=date(2026, 9, 1), due_date=date(2026, 10, 1))
    assert picked(await overview(world)) == ["F-oldest", "F-1042", "F-newer"]

  async def test_offers_nothing_while_the_product_switch_is_off_or_a_collections_provider_reminds(
    self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    refuse_reads(monkeypatch, "load_reminder_context")
    off = await overview(world, sending_enabled=False)
    assert (off["pickable"], off["overdueCount"], off["pickableTruncated"]) == ([], 1, False)
    await insert_connection(world.session, world.company, world.user)
    connected = await overview(world)
    assert (connected["collectionsConnected"], connected["pickable"]) == (True, [])

  async def test_counts_and_offers_what_the_one_overdue_rule_counts_never_a_sent_credit_note_or_a_proforma(self, world: ReminderWorld) -> None:
    await world.another("KR-7", credited_invoice_id=await world.another("F-7", **{**OLD, "status": "credited"}), **OLD)
    await world.another("PF-1", document_type="proforma", **OLD)
    await world.set("invoices", await world.another("F-paid", **OLD), remaining_amount=Decimal(0))
    await world.another("F-today", due_date=NOW.date())
    answer = await overview(world)
    assert (answer["overdueCount"], picked(answer)) == (1, ["F-1042"])

  async def test_says_when_there_were_more_overdue_invoices_than_it_looked_at(self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.another("F-newer", invoice_date=date(2026, 10, 5), due_date=date(2026, 11, 5))
    monkeypatch.setattr(reminders_overview, "PICKABLE_SCAN_LIMIT", 1)
    answer = await overview(world)
    assert (answer["overdueCount"], answer["pickableTruncated"], picked(answer)) == (2, True, ["F-newer"])

  async def test_decides_the_pick_list_from_the_ladders_own_start_while_reminders_are_on(self, world: ReminderWorld) -> None:
    # Dated after the turn-on: the ladder follows it (level 1 due 2026-12-20), so a pick would send it early.
    await world.another("F-in-ladder", invoice_date=date(2026, 12, 5), due_date=date(2026, 12, 10))
    # Off, the same invoice is older than a turn-on now: it may be picked.
    assert picked(await overview(world)) == ["F-1042", "F-in-ladder"]
    await turn_on(world)
    enabled = await overview(world)
    assert (picked(enabled), enabled["offerableCount"]) == (["F-1042"], 1)

  async def test_reads_reminders_as_on_only_with_the_product_switch(self, world: ReminderWorld) -> None:
    await turn_on(world)
    on = await overview(world)
    assert (on["enabled"], on["enabledAt"]) == (True, "2026-12-01T08:00:00+00:00")
    dark = await overview(world, sending_enabled=False)
    assert (dark["enabled"], dark["available"]) == (False, False)


class TestLoadReminderSummary:
  async def test_counts_the_invoices_the_sheet_could_offer_in_one_query_without_deciding_any(
    self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    refuse_reads(monkeypatch, "load_reminder_context")
    # Owed, partly paid and sent from Fortknox: counted, like F-1042.
    await world.another("F-part", **{**OLD, "status": "partially_paid", "remaining_amount": Decimal(400)})
    # Each of these is left out by one condition.
    await world.another("F-unsent", delivered=False, **OLD)
    await world.another("F-today", due_date=NOW.date())
    await world.another("PF-1", document_type="proforma", **OLD)
    # The number comes from the customer's mandate; here it is written as it is.
    await world.run("ALTER TABLE invoices DISABLE TRIGGER invoices_sync_autogiro_payer_number")
    await world.another("F-autogiro", autogiro_payer_number="123", **OLD)
    await world.another(None, is_self_billed=True, external_invoice_number="S-1", **OLD)
    for name, columns in {"Utan": {}, "Tom": {"email": ""}, "Aldrig": {"email": "a@example.se", "reminders_excluded": True}}.items():
      customer = await insert_customer(world.session, world.company, world.user, name, **columns)
      await world.another(f"F-{name}", customer_id=customer, **OLD)
    assert await summary(world) == {"available": True, "enabled": False, "enabledAt": None, "collectionsConnected": False, "offerableCount": 2}

  async def test_asks_no_count_where_the_offer_cannot_show_reminders_on_a_collections_provider_the_product_switch_off(
    self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    refuse_reads(monkeypatch, "_count_offerable_invoices")
    dark = await summary(world, sending_enabled=False)
    assert (dark["available"], dark["offerableCount"]) == (False, 0)
    await turn_on(world)
    on = await summary(world)
    assert (on["enabled"], on["enabledAt"], on["offerableCount"]) == (True, "2026-12-01T08:00:00+00:00", 0)
    await world.settings(send_invoice_reminders=False)
    await insert_connection(world.session, world.company, world.user)
    connected = await summary(world)
    assert (connected["enabled"], connected["collectionsConnected"], connected["offerableCount"]) == (False, True, 0)

  async def test_fails_when_the_count_fails_rather_than_offer_a_wrong_number(self, world: ReminderWorld) -> None:
    await world.run("ALTER TABLE invoice_deliveries RENAME TO invoice_deliveries_hidden")
    with pytest.raises(DBAPIError, match="invoice_deliveries"):
      await summary(world)
