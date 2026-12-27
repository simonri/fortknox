"""The world the reminders library's tests run in, in the migrated database: a company that turned reminders on 2026-11-01, a bank
synced within the day, and one delivered invoice of 1 250 kr due 2026-12-02, whose level 1 falls due on NOW's day."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from api.invoices.collections_rows import Row, read_rows
from api.invoices.reminders_dispatch import DispatchReminderOutcome, ReminderSender, dispatch_reminder
from api.invoices.reminders_fake_channel import FakeReminderChannel
from api.mailer.service import EmailAttachment
from api.tests.invoicing.collections_world import insert_delivered, seed_bank
from api.tests.invoicing.conftest import insert_customer, insert_invoice, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Noon in Stockholm.
NOW = datetime(2026, 12, 17, 11, tzinfo=UTC)
PDF = EmailAttachment(filename="Faktura F-1042.pdf", content=b"%PDF-1.7", content_type="application/pdf")


@dataclass
class ReminderWorld:
  session: AsyncSession
  company: UUID
  user: UUID
  invoice: UUID
  customer: UUID
  bank: str
  channel: FakeReminderChannel = field(default_factory=FakeReminderChannel)

  async def run(self, sql: str, **params: Any) -> None:
    await self.session.execute(text(sql), params)

  async def set(self, table: str, row_id: UUID | str, **values: Any) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in values)
    await self.run(f"UPDATE {table} SET {sets} WHERE id = CAST(:row_id AS uuid)", row_id=str(row_id), **values)

  async def settings(self, **values: Any) -> None:
    await upsert_settings(self.session, self.company, self.user, **values)

  async def reminder(self, level: int, **values: Any) -> None:
    """A reminder already on record: sent, approved by the user, unless said otherwise."""
    row: Mapping[str, Any] = {
      "invoice_id": self.invoice,
      "company_id": self.company,
      "user_id": self.user,
      "reminder_level": level,
      "email_to": "kund@example.se",
      "status": "sent",
      "mode": "approved",
      "action_token": f"tok-{level}",
      **values,
    }
    await self.session.execute(text(f"INSERT INTO invoice_reminders ({', '.join(row)}) VALUES ({', '.join(f':{k}' for k in row)})"), dict(row))

  async def reminders(self) -> list[Row]:
    return await read_rows(self.session, "SELECT * FROM invoice_reminders WHERE company_id = :c ORDER BY reminder_level", c=self.company)

  async def imported(self) -> None:
    await self.run(
      """INSERT INTO migration_source_records (company_id, user_id, provider, account_key, resource, source_id, target_id)
         VALUES (:c, :u, 'fortnox', '1', 'salesInvoices', '1', :i)""",
      c=self.company,
      u=self.user,
      i=self.invoice,
    )

  async def dispatch(self, **overrides: Any) -> DispatchReminderOutcome:
    async def base_url(_company: UUID) -> str:
      return "https://app.fortknox.example"

    async def sender(*_: Any) -> ReminderSender:
      return ReminderSender()

    async def invoice_pdf(*_: Any) -> EmailAttachment | None:
      return PDF

    values: dict[str, Any] = {
      "company_id": self.company,
      "invoice_id": self.invoice,
      "level": 1,
      "actor_user_id": self.user,
      "mode": "approved",
      "channel": self.channel,
      "now": lambda: NOW,
      "sending_enabled": True,
      "base_url": base_url,
      "sender": sender,
      "invoice_pdf": invoice_pdf,
      **overrides,
    }
    return await dispatch_reminder(self.session, **values)


async def create_reminder_world(session: AsyncSession, company: UUID, user: UUID) -> ReminderWorld:
  # The stamp is the clock's; these tests run on a day of their own.
  await session.execute(text("ALTER TABLE company_settings DISABLE TRIGGER company_settings_stamp_reminders_enabled_at"))
  await upsert_settings(
    session,
    company,
    user,
    company_name="Säljaren AB",
    email="faktura@saljaren.se",
    send_invoice_reminders=True,
    reminders_enabled_at=datetime(2026, 11, 1, 9, tzinfo=UTC),
    reminder_days_level_1=15,
    reminder_days_level_2=30,
    reminder_days_level_3=45,
    ore_rounding=False,
  )
  _, bank = await seed_bank(session, company, user, NOW - timedelta(hours=1))
  customer = await insert_customer(session, company, user, "Kund AB", email="kund@example.se", invoice_email_cc_addresses=["ekonomi@kund.se"])
  invoice = await insert_invoice(
    session,
    company,
    user,
    status="sent",
    invoice_number="F-1042",
    customer_id=customer,
    invoice_date=date(2026, 11, 2),
    due_date=date(2026, 12, 2),
    subtotal=Decimal(1000),
    vat_amount=Decimal(250),
    total=Decimal(1250),
    remaining_amount=Decimal(1250),
  )
  await insert_delivered(session, company, user, str(invoice))
  return ReminderWorld(session, company, user, invoice, customer, bank)
