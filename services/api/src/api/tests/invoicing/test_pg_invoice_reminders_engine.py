"""Port of tests/pg/invoice-reminders-engine.pg.test.ts: the reminder sender's ledger. One invoice_reminders row per
invoice and level, written as reserved before the send; a provider message id belongs to one reminder; a provider report
never downgrades a worse one (apply_invoice_reminder_provider_status); company_settings.reminders_enabled_at moves with
the toggle and nothing else; the customer's note with an answer is bounded and readable by the company's members.

apply_invoice_reminder_provider_status is import_export's PortStub, so its cases are needs_stub. It takes no caller from
outside the server (the mail webhook is its only one), so "every caller but the service role" has no counterpart: Fortknox
has no database roles (PLAN 4.1 step 4). The member's read runs through the ORM's company scope, which replaces RLS."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.invoicing import InvoiceReminder
from api.parties.rpc import RpcError
from api.sie import service as sie_service
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PROVIDER_STUB = "api.sie.service.apply_invoice_reminder_provider_status"


@dataclass
class Ledger:
  session: AsyncSession
  s: Seeded
  invoice: UUID

  async def reserve(self, level: int = 1) -> UUID:
    return await scalar(
      self.session,
      """INSERT INTO invoice_reminders (invoice_id, user_id, company_id, reminder_level, email_to, mode)
         VALUES (:i, :u, :c, :l, 'kund@example.se', 'approved') RETURNING id""",
      i=self.invoice,
      u=self.s.user_id,
      c=self.s.company_id,
      l=level,
    )


async def seed(session: AsyncSession) -> Ledger:
  s = await seed_company(session)
  customer = await insert_customer(session, s.company_id, s.user_id, "Kund AB", customer_type="swedish_business")
  invoice = await insert_invoice(
    session,
    s.company_id,
    s.user_id,
    status="sent",
    invoice_number=f"F-{uuid4()}",
    customer_id=customer,
    invoice_date=date(2026, 11, 2),
    due_date=date(2026, 12, 2),
    subtotal=Decimal(1000),
    vat_amount=Decimal(250),
    total=Decimal(1250),
    creation_complete=True,
  )
  return Ledger(session, s, invoice)


async def update(session: AsyncSession, reminder: UUID, assignments: str, **params: Any) -> None:
  await session.execute(text(f"UPDATE invoice_reminders SET {assignments} WHERE id = :id"), {"id": reminder, **params})


class TestLedger:
  async def test_starts_a_reminder_reserved_without_sent_at(self, session: AsyncSession) -> None:
    reminder = await (await seed(session)).reserve()
    row = (await session.execute(text("SELECT status, sent_at FROM invoice_reminders WHERE id = :id"), {"id": reminder})).one()
    assert tuple(row) == ("reserved", None)

  async def test_holds_one_reminder_per_invoice_and_level(self, session: AsyncSession) -> None:
    ledger = await seed(session)
    await ledger.reserve(1)
    async with refused(session) as r:
      await ledger.reserve(1)
    assert (r.sqlstate, r.constraint) == ("23505", "invoice_reminders_invoice_level_key")
    assert await ledger.reserve(2)

  async def test_refuses_a_sent_reminder_without_sent_at_and_a_failed_one_without_failed_at(self, session: AsyncSession) -> None:
    reminder = await (await seed(session)).reserve()
    for status in ("sent", "failed"):
      async with refused(session) as r:
        await update(session, reminder, f"status = '{status}'")
      assert r.sqlstate == "23514", status
    await update(session, reminder, "status = 'sent', sent_at = now()")

  async def test_gives_a_provider_message_id_to_one_reminder(self, session: AsyncSession) -> None:
    first, second = await (await seed(session)).reserve(), await (await seed(session)).reserve()
    carry = "provider = :p, provider_message_id = 'msg-1'"
    await update(session, first, carry, p="resend")
    async with refused(session) as r:
      await update(session, second, carry, p="resend")
    assert (r.sqlstate, r.constraint) == ("23505", "invoice_reminders_provider_message_key")
    # Another provider may reuse the same id.
    await update(session, second, carry, p="smtp")

  @pytest.mark.parametrize("assignment", ["status = 'queued'", "channel = 'sms'", "mode = 'cron'", "provider_status = 'opened'"])
  async def test_refuses_an_unknown_status_channel_mode_or_provider_status(self, session: AsyncSession, assignment: str) -> None:
    reminder = await (await seed(session)).reserve()
    async with refused(session) as r:
      await update(session, reminder, assignment)
    assert r.sqlstate == "23514"


async def sent_reminder(session: AsyncSession, message_id: str) -> UUID:
  reminder = await (await seed(session)).reserve()
  await update(session, reminder, "status = 'sent', sent_at = now(), provider = 'resend', provider_message_id = :m", m=message_id)
  return reminder


async def report(session: AsyncSession, message_id: str, status: str, occurred_at: str) -> UUID | None:
  return await sie_service.apply_invoice_reminder_provider_status(session, "resend", message_id, status, datetime.fromisoformat(occurred_at), "detail")


async def provider_status_of(session: AsyncSession, reminder: UUID) -> str | None:
  return await scalar(session, "SELECT provider_status FROM invoice_reminders WHERE id = :id", id=reminder)


@pytest.mark.needs_stub(PROVIDER_STUB)
class TestApplyInvoiceReminderProviderStatus:
  async def test_records_a_report_on_the_sent_reminder_that_carries_the_message_id(self, session: AsyncSession) -> None:
    message_id = f"msg-{uuid4()}"
    reminder = await sent_reminder(session, message_id)
    assert await report(session, message_id, "delivered", "2026-12-17T10:00:00Z") == reminder
    assert await provider_status_of(session, reminder) == "delivered"

  async def test_never_lets_a_later_or_milder_report_hide_a_bounce(self, session: AsyncSession) -> None:
    message_id = f"msg-{uuid4()}"
    reminder = await sent_reminder(session, message_id)
    await report(session, message_id, "bounced", "2026-12-17T10:00:00Z")
    assert await report(session, message_id, "delivered", "2026-12-17T11:00:00Z") == reminder
    assert await provider_status_of(session, reminder) == "bounced"

  async def test_matches_nothing_for_an_unknown_id_or_a_reminder_that_is_not_sent(self, session: AsyncSession) -> None:
    assert await report(session, f"msg-{uuid4()}", "bounced", "2026-12-17T10:00:00Z") is None
    reserved = await (await seed(session)).reserve()
    await update(session, reserved, "provider = 'resend', provider_message_id = 'reserved-only'")
    assert await report(session, "reserved-only", "bounced", "2026-12-17T10:00:00Z") is None
    assert await provider_status_of(session, reserved) is None

  async def test_refuses_an_unknown_status(self, session: AsyncSession) -> None:
    with pytest.raises(RpcError, match="unsupported invoice reminder provider status: opened") as raised:
      await report(session, f"msg-{uuid4()}", "opened", "2026-12-17T10:00:00Z")
    assert raised.value.code == "22023"


async def seed_settings(session: AsyncSession, send_reminders: bool) -> UUID:
  s = await seed_company(session)
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": s.company_id})
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, send_invoice_reminders) VALUES (:u, :c, :on)"),
    {"u": s.user_id, "c": s.company_id, "on": send_reminders},
  )
  return s.company_id


async def stamp_of(session: AsyncSession, company_id: UUID) -> datetime | None:
  return await scalar(session, "SELECT reminders_enabled_at FROM company_settings WHERE company_id = :c", c=company_id)


class TestRemindersEnabledAt:
  @staticmethod
  async def write(session: AsyncSession, company_id: UUID, assignment: str) -> datetime | None:
    await session.execute(text(f"UPDATE company_settings SET {assignment} WHERE company_id = :c"), {"c": company_id})
    return await stamp_of(session, company_id)

  async def test_is_stamped_when_reminders_start_on_and_empty_while_they_are_off(self, session: AsyncSession) -> None:
    assert isinstance(await stamp_of(session, await seed_settings(session, True)), datetime)
    assert await stamp_of(session, await seed_settings(session, False)) is None

  async def test_moves_with_the_toggle(self, session: AsyncSession) -> None:
    company = await seed_settings(session, False)
    assert isinstance(await self.write(session, company, "send_invoice_reminders = true"), datetime)
    assert await self.write(session, company, "send_invoice_reminders = false") is None

  async def test_keeps_the_stamp_on_other_writes_and_ignores_a_direct_write_to_it(self, session: AsyncSession) -> None:
    company = await seed_settings(session, True)
    # The test is one transaction, where a new stamp (now()) would equal the old one: age it first.
    trigger = "TRIGGER company_settings_stamp_reminders_enabled_at"
    await session.execute(text(f"ALTER TABLE company_settings DISABLE {trigger}"))
    stamped = await self.write(session, company, "reminders_enabled_at = '2026-11-01T09:00:00Z'")
    await session.execute(text(f"ALTER TABLE company_settings ENABLE {trigger}"))
    assert stamped is not None
    for assignment in ("reminder_days_level_1 = 10", "send_invoice_reminders = true", "reminders_enabled_at = '2020-01-01'"):
      assert await self.write(session, company, assignment) == stamped, assignment


async def test_customers_reminders_excluded_starts_false(session: AsyncSession) -> None:
  s = await seed_company(session)
  customer = await insert_customer(session, s.company_id, s.user_id, "Kund AB", customer_type="swedish_business")
  assert await scalar(session, "SELECT reminders_excluded FROM customers WHERE id = :id", id=customer) is False


class TestResponseNote:
  async def test_keeps_a_note_of_up_to_1000_characters_and_refuses_an_empty_or_longer_one(self, session: AsyncSession) -> None:
    reminder = await (await seed(session)).reserve()
    await update(session, reminder, "response_note = :n", n="x" * 1000)
    for note in ("", "x" * 1001):
      async with refused(session) as r:
        await update(session, reminder, "response_note = :n", n=note)
      assert r.sqlstate == "23514", len(note)

  async def test_is_readable_by_a_member_of_the_company(self, session: AsyncSession) -> None:
    ledger, other = await seed(session), await seed_company(session)
    reminder = await ledger.reserve()
    await update(session, reminder, "response_note = 'Betalt den 3 december'")
    note = select(InvoiceReminder.response_note).where(InvoiceReminder.id == reminder)
    async with company_scope(session, ledger.s.user_id, ledger.s.company_id):
      assert await session.scalar(note) == "Betalt den 3 december"
    async with company_scope(session, other.user_id, other.company_id):
      assert await session.scalar(note) is None
