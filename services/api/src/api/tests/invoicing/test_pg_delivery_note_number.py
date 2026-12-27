"""Port of tests/pg/delivery-note-number.pg.test.ts (accounted#33): generate_delivery_note_number padded with LPAD(n, 3,
'0'), and LPAD cuts a longer string, so counter 1000 came out as FS-<year>100 and collided with delivery note 100 of the
same year."""

from datetime import date

import pytest
from api.invoices.numbering import generate_delivery_note_number
from api.tests.fixtures.pg import Seeded, scalar, seed_company, swedish_today
from api.tests.invoicing.conftest import insert_invoice, upsert_settings
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def company_at_counter(session: AsyncSession, next_delivery_note_number: int) -> Seeded:
  s = await seed_company(session)
  await upsert_settings(session, s.company_id, s.user_id, next_delivery_note_number=next_delivery_note_number)
  return s


async def current_year(session: AsyncSession) -> str:
  return await scalar(session, "SELECT EXTRACT(YEAR FROM public.stockholm_today())::text")


class TestTheSwedishYear:
  async def test_numbers_a_note_of_new_years_night_with_the_new_year(self, session: AsyncSession) -> None:
    s = await company_at_counter(session, 1)
    async with swedish_today(session, date(2031, 1, 1)):
      assert await generate_delivery_note_number(session, s.company_id) == "FS-2031001"


class TestNeverTruncates:
  async def test_gives_counters_999_1000_and_1001_all_their_digits(self, session: AsyncSession) -> None:
    year = await current_year(session)
    s = await company_at_counter(session, 999)
    assert [await generate_delivery_note_number(session, s.company_id) for _ in range(3)] == [f"FS-{year}999", f"FS-{year}1000", f"FS-{year}1001"]
    assert await scalar(session, "SELECT next_delivery_note_number FROM company_settings WHERE company_id = :c", c=s.company_id) == 1002

  async def test_keeps_three_digits_below_1000_as_before(self, session: AsyncSession) -> None:
    year = await current_year(session)
    s = await company_at_counter(session, 1)
    assert [await generate_delivery_note_number(session, s.company_id) for _ in range(2)] == [f"FS-{year}001", f"FS-{year}002"]

  async def test_numbers_note_1000_next_to_an_existing_note_100_of_the_same_year(self, session: AsyncSession) -> None:
    year = await current_year(session)
    s = await company_at_counter(session, 1000)
    await insert_invoice(session, s.company_id, s.user_id, invoice_number=f"FS-{year}100", document_type="delivery_note")
    number = await generate_delivery_note_number(session, s.company_id)
    assert number == f"FS-{year}1000"
    # Before the fix this number was FS-<year>100 and the insert failed on idx_invoices_company_invoice_number.
    await insert_invoice(session, s.company_id, s.user_id, invoice_number=number, document_type="delivery_note")
