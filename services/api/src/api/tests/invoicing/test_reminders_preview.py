"""Port of src/lib/reminders/__tests__/preview.test.ts over the real database."""

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices import reminders_preview
from api.invoices.reminders_preview import NoInvoiceToPreviewError, ReminderPreview, render_reminder_preview
from api.models.user import User
from api.tests.invoicing.reminders_world import NOW, ReminderWorld, create_reminder_world
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> ReminderWorld:
  async def base_url(_company: UUID) -> str:
    return "https://app.fortknox.example"

  monkeypatch.setattr(reminders_preview, "get_base_url_for_company", base_url)
  return await create_reminder_world(session, company, user.id)


async def preview(world: ReminderWorld, **options: Any) -> ReminderPreview:
  return await render_reminder_preview(world.session, world.company, now=NOW, **options)


async def test_renders_the_invoices_reminder_at_the_level_a_pick_would_send_with_an_inert_answer_link(world: ReminderWorld) -> None:
  shown = await preview(world, invoice_id=world.invoice)
  assert (shown["invoiceId"], shown["invoiceNumber"], shown["level"], shown["to"]) == (str(world.invoice), "F-1042", 1, "kund@example.se")
  assert shown["decision"] == {"kind": "remind", "level": 1}
  assert shown["subject"].startswith("Vänlig påminnelse: Faktura F-1042")
  assert "https://app.fortknox.example/invoice-action/exempel" in shown["html"]


async def test_says_when_a_pick_would_send_nothing_and_why_beside_the_mail_it_shows(world: ReminderWorld) -> None:
  # Level 1 went out two days ago: level 2 waits for its day.
  await world.reminder(1, sent_at=datetime(2026, 12, 15, 9, tzinfo=UTC))
  shown = await preview(world, invoice_id=world.invoice)
  assert (shown["decision"]["kind"], shown["decision"].get("reason"), shown["level"]) == ("skip", "not_due", 1)

  await world.reminder(2, sent_at=datetime(2026, 12, 15, 10, tzinfo=UTC))
  await world.reminder(3, sent_at=datetime(2026, 12, 15, 11, tzinfo=UTC))
  assert (await preview(world, invoice_id=world.invoice))["decision"] == {"kind": "skip", "reason": "complete"}

  await world.set("customers", world.customer, reminders_excluded=True)
  assert (await preview(world, invoice_id=world.invoice))["decision"] == {"kind": "skip", "reason": "customer_excluded"}


async def test_decides_as_a_pick_so_an_invoice_older_than_the_turn_on_may_be_reminded(world: ReminderWorld) -> None:
  await world.set("invoices", world.invoice, invoice_date=date(2026, 10, 1))
  assert (await preview(world, invoice_id=world.invoice))["decision"] == {"kind": "remind", "level": 1}


async def test_shows_the_level_asked_for(world: ReminderWorld) -> None:
  shown = await preview(world, invoice_id=world.invoice, level=3)
  assert (shown["level"], shown["decision"]) == (3, {"kind": "remind", "level": 1})
  assert shown["subject"].startswith("Slutlig påminnelse")
  # The final reminder's own pay-by row: the preview date plus FINAL_REMINDER_PAY_WITHIN_DAYS.
  assert 'Betala senast:</td><td style="padding: 6px 0; text-align: right;">2026-12-25</td>' in shown["html"]


async def test_takes_the_companys_latest_overdue_invoice_without_one_and_refuses_with_none_at_all(world: ReminderWorld) -> None:
  await world.another("F-older", due_date=date(2026, 11, 20))
  assert (await preview(world))["invoiceNumber"] == "F-1042"
  await world.run("UPDATE invoices SET status = 'draft' WHERE company_id = :c", c=world.company)
  with pytest.raises(NoInvoiceToPreviewError):
    await preview(world)


async def test_never_samples_a_sent_credit_note_or_a_proforma_past_its_date_the_one_overdue_rule(world: ReminderWorld) -> None:
  # A sent credit note (nothing remaining) and a proforma, both due later than the real overdue invoice.
  original = await world.another("F-7", status="credited", invoice_date=date(2026, 11, 1))
  await world.another("KR-7", credited_invoice_id=original, remaining_amount=Decimal(0), invoice_date=date(2026, 11, 20), due_date=date(2026, 12, 10))
  await world.another("PF-1", document_type="proforma", invoice_date=date(2026, 11, 21), due_date=date(2026, 12, 11))
  assert (await preview(world))["invoiceNumber"] == "F-1042"

  # Nothing overdue: the latest issued real invoice, still never the credit note or the proforma. A paid sample shows its amount.
  await world.set("invoices", world.invoice, status="paid", remaining_amount=Decimal(0))
  paid = await preview(world)
  assert (paid["invoiceNumber"], paid["decision"]) == ("F-1042", {"kind": "skip", "reason": "paid"})
  [still_owed] = re.findall(r'font-size: 18px[^>]*>([^<]*)<', paid["html"])
  assert still_owed.replace("\u00a0", " ").startswith("1 250")

  await world.set("invoices", world.invoice, status="draft")
  with pytest.raises(NoInvoiceToPreviewError):
    await preview(world)


async def test_refuses_an_invoice_without_a_customer(world: ReminderWorld) -> None:
  invoice = await world.another("F-1", customer_id=None)
  with pytest.raises(NoInvoiceToPreviewError):
    await preview(world, invoice_id=invoice)
