"""Port of src/lib/reminders/__tests__/facts.test.ts over the real database."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.reminders_facts import ReminderContext, ReminderInvoiceNotFoundError, load_reminder_context
from api.invoices.reminders_policy import ReminderHistoryEntry, ReminderInvoiceFacts
from api.models.user import User
from api.tests.invoicing.collections_world import insert_connection
from api.tests.invoicing.conftest import insert_invoice
from api.tests.invoicing.reminders_world import NOW, ReminderWorld, create_reminder_world
from api.tests.ledger.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> ReminderWorld:
  return await create_reminder_world(session, company, user.id)


async def load(world: ReminderWorld) -> ReminderContext:
  return await load_reminder_context(world.session, world.company, world.invoice)


async def test_reads_a_delivered_owed_invoice_of_our_own_with_no_history(world: ReminderWorld) -> None:
  ctx = await load(world)
  assert ctx.company_inactive is False
  assert ctx.facts == ReminderInvoiceFacts(
    kind="invoice",
    status="sent",
    invoice_date="2026-11-02",
    due_date="2026-12-02",
    remaining=Decimal(1250),
    credited=False,
    delivery="delivered",
    imported=False,
    autogiro=False,
    recipient="kund@example.se",
    customer_excluded=False,
    with_collections=False,
  )
  assert ctx.history == []


async def test_owes_what_is_left_after_a_part_payment_and_nothing_when_the_books_say_nothing_remains(world: ReminderWorld) -> None:
  await world.set("invoices", world.invoice, status="partially_paid", paid_amount=1000, remaining_amount=250)
  ctx = await load(world)
  assert (ctx.facts.remaining, ctx.amount) == (250, 1250)
  await world.set("invoices", world.invoice, status="sent", paid_amount=0, remaining_amount=0)
  assert (await load(world)).facts.remaining == 0


async def test_tells_a_credit_note_a_proforma_and_a_self_billed_invoice_apart_from_an_owed_one(world: ReminderWorld) -> None:
  original = await insert_invoice(world.session, world.company, world.user, status="sent", invoice_number="F-1")
  changes: list[dict[str, Any]] = [
    {"credited_invoice_id": original},
    {"total": -500},
    {"document_type": "proforma"},
    {"is_self_billed": True, "invoice_number": None, "external_invoice_number": "SF-1"},
  ]
  for change in changes:
    async with world.session.begin_nested() as savepoint:
      await world.run("ALTER TABLE invoices DISABLE TRIGGER USER")
      await world.set("invoices", world.invoice, **change)
      assert (await load(world)).facts.kind == "other", change
      await savepoint.rollback()


async def test_sees_a_credit_note_against_it_unless_that_is_cancelled(world: ReminderWorld) -> None:
  credit = await insert_invoice(world.session, world.company, world.user, status="cancelled", credited_invoice_id=world.invoice)
  assert (await load(world)).facts.credited is False
  await world.run("ALTER TABLE invoices DISABLE TRIGGER USER")
  await world.set("invoices", credit, status="draft")
  assert (await load(world)).facts.credited is True


async def test_reads_imported_undelivered_autogiro_excluded_and_addressless_invoices(world: ReminderWorld) -> None:
  await world.imported()
  assert (await load(world)).facts.imported is True
  await world.run("UPDATE invoice_deliveries SET provider_status = 'bounced' WHERE invoice_id = :i", i=world.invoice)
  assert (await load(world)).facts.delivery == "not_delivered"
  # The number is the mandate's (invoices_sync_autogiro_payer_number).
  await world.run("ALTER TABLE invoices DISABLE TRIGGER USER")
  await world.set("invoices", world.invoice, autogiro_payer_number="778899")
  assert (await load(world)).facts.autogiro is True
  await world.set("customers", world.customer, reminders_excluded=True)
  assert (await load(world)).facts.customer_excluded is True
  for email in ("not an address", None):
    await world.set("customers", world.customer, email=email)
    assert (await load(world)).facts.recipient is None
  await world.set("customers", world.customer, email=" kund@example.se ")
  assert (await load(world)).facts.recipient == "kund@example.se"


async def test_an_invoice_without_a_customer_has_nobody_to_remind(world: ReminderWorld) -> None:
  await world.run("ALTER TABLE invoices DISABLE TRIGGER USER")
  await world.set("invoices", world.invoice, customer_id=None)
  ctx = await load(world)
  assert (ctx.customer, ctx.facts.recipient) == (None, None)


async def test_sees_the_collections_provider(world: ReminderWorld) -> None:
  """A connected company; an open case is the guard's own test (test_collections_reminder_guard)."""
  await insert_connection(world.session, world.company, world.user)
  assert (await load(world)).facts.with_collections is True


async def test_marks_an_archived_company_and_a_reset_source_and_a_sandbox_inactive(world: ReminderWorld, user: User) -> None:
  replacement = await make_company(world.session, user)
  await world.set("companies", world.company, archived_at=datetime(2026, 10, 1, tzinfo=UTC))
  assert (await load(world)).company_inactive is True
  await world.set("companies", world.company, archived_at=None)
  assert (await load(world)).company_inactive is False
  await world.run("ALTER TABLE company_settings DISABLE TRIGGER USER")
  await world.settings(is_sandbox=True)
  assert (await load(world)).company_inactive is True
  await world.settings(is_sandbox=False)
  await world.run("ALTER TABLE company_migration_resets DISABLE TRIGGER USER")
  await world.run(
    """INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
       VALUES (:c, :r, 'owner confirmed archive and replace for the test', '{}', '{}')""",
    c=world.company,
    r=replacement,
  )
  assert (await load(world)).company_inactive is True


async def test_maps_the_reminder_history_the_old_senders_rows_as_legacy(world: ReminderWorld) -> None:
  # 23:30 UTC on 12-16 is 12-17 in Stockholm.
  await world.reminder(1, sent_at=datetime(2026, 12, 16, 23, 30, tzinfo=UTC), provider_status="delivered")
  await world.reminder(2, status="reserved", mode="automatic")
  await world.reminder(3, sent_at=datetime(2026, 5, 21, 8, tzinfo=UTC), response_type="disputed", mode=None)
  assert (await load(world)).history == [
    ReminderHistoryEntry(level=1, status="sent", sent_on="2026-12-17", provider_status="delivered", response_type=None, legacy=False),
    ReminderHistoryEntry(level=2, status="reserved", sent_on=None, provider_status=None, response_type=None, legacy=False),
    ReminderHistoryEntry(level=3, status="sent", sent_on="2026-05-21", provider_status=None, response_type="disputed", legacy=True),
  ]


async def test_reads_a_failed_send_as_unknown_unless_the_refusal_is_on_record(world: ReminderWorld) -> None:
  for level, unknown in ((1, False), (2, True), (3, None)):
    await world.reminder(level, status="failed", failed_at=NOW, error_code="X", outcome_unknown=unknown)
  assert [h.outcome_unknown for h in (await load(world)).history] == [False, True, True]


async def test_refuses_an_invoice_the_company_does_not_have(world: ReminderWorld, user: User) -> None:
  other = await make_company(world.session, user)
  theirs = await insert_invoice(world.session, other, user.id, status="sent", invoice_number="B-1", due_date=date(2026, 12, 2))
  for invoice_id in (uuid4(), theirs):
    with pytest.raises(ReminderInvoiceNotFoundError):
      await load_reminder_context(world.session, world.company, invoice_id)
