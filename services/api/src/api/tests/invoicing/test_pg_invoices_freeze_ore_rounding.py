"""Port of tests/pg/invoices-freeze-ore-rounding.pg.test.ts: invoices.ore_rounding freezes at issue (crm#1487).

A draft without its own choice follows the company setting; issued, or inserted already issued, without one it takes the company's
setting of that day, and an issued invoice keeps the choice it was issued with whatever the setting or a later write says."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.invoicing import Invoice
from api.tests.fixtures.pg import Seeded, scalar, seed_company, set_active_company
from api.tests.invoicing.conftest import insert_invoice, upsert_settings
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass
class Books:
  session: AsyncSession
  s: Seeded

  async def company_rounds(self, on: bool) -> None:
    await upsert_settings(self.session, self.s.company_id, self.s.user_id, ore_rounding=on)

  async def invoice(self, status: str = "draft", *, total: str = "4.38", **columns: Any) -> UUID:
    return await insert_invoice(
      self.session,
      self.s.company_id,
      self.s.user_id,
      status=status,
      invoice_number=f"F-{uuid4()}",
      total=Decimal(total),
      creation_complete=True,
      **columns,
    )

  async def set(self, invoice: UUID, assignments: str) -> None:
    await self.session.execute(text(f"UPDATE invoices SET {assignments} WHERE id = :i"), {"i": invoice})

  async def rounding(self, invoice: UUID) -> bool | None:
    return await scalar(self.session, "SELECT ore_rounding FROM invoices WHERE id = :i", i=invoice)


@pytest_asyncio.fixture
async def b(session: AsyncSession) -> Books:
  return Books(session, await seed_company(session))


async def test_a_draft_follows_the_company_issued_it_keeps_the_setting_of_that_day(b: Books) -> None:
  await b.company_rounds(False)
  draft = await b.invoice()
  assert await b.rounding(draft) is None
  await b.set(draft, "status = 'sent'")
  assert await b.rounding(draft) is False

  await b.company_rounds(True)
  later = await b.invoice()
  assert (await b.rounding(draft), await b.rounding(later)) == (False, None)


async def test_keeps_an_explicit_choice_made_on_the_draft(b: Books) -> None:
  await b.company_rounds(False)
  draft = await b.invoice(ore_rounding=True)
  await b.set(draft, "status = 'sent'")
  assert await b.rounding(draft) is True


async def test_nobody_rewrites_the_choice_on_an_issued_invoice(b: Books) -> None:
  await b.company_rounds(True)
  issued = await b.invoice("sent", ore_rounding=False)
  await b.set(issued, "ore_rounding = NULL")
  assert await b.rounding(issued) is False
  await b.set(issued, "ore_rounding = true, status = 'paid'")
  assert await b.rounding(issued) is False


async def test_inserted_already_issued_it_takes_the_companys_setting_on_without_settings(b: Books) -> None:
  await b.company_rounds(False)
  assert await b.rounding(await b.invoice("paid")) is False

  without_settings = Books(b.session, await seed_company(b.session))
  assert await without_settings.rounding(await without_settings.invoice("sent")) is True


async def test_a_credit_note_put_back_to_draft_is_free_again_and_freezes_on_reissue(b: Books) -> None:
  await b.company_rounds(True)
  original = await b.invoice("sent", ore_rounding=False)
  credit = await b.invoice("sent", total="-4.38", credited_invoice_id=original)
  assert await b.rounding(credit) is True

  await b.set(credit, "status = 'draft', ore_rounding = false")
  assert await b.rounding(credit) is False
  await b.set(credit, "status = 'sent'")
  assert await b.rounding(credit) is False


async def test_freezes_when_a_member_issues_the_invoice_in_their_company_scope(b: Books) -> None:
  await b.company_rounds(False)
  await set_active_company(b.session, b.s.user_id, b.s.company_id)
  draft = await b.invoice()
  async with company_scope(b.session, b.s.user_id, b.s.company_id):
    await b.session.execute(update(Invoice).where(Invoice.id == draft).values(status="sent"))
    assert (await b.session.execute(select(Invoice.ore_rounding).where(Invoice.id == draft))).scalar_one() is False
