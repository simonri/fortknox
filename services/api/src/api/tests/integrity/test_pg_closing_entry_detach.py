"""Port of tests/pg/closing-entry-detach.pg.test.ts: the escape hatch in enforce_opening_balance_immutability (migration
20260720140000).

fiscal_periods.closing_entry_id changes once set only when the closing entry it names is reversed AND a posted storno
(source_type storno, reverses_id) points at it, the chain only the engine's reversal produces. A replacement must be a posted
year_end entry of the same company and period. The undo of a year-end closing relies on it. Accounted's cases built on each
other's rows; here each builds its own."""

from datetime import date
from uuid import UUID

import pytest
import pytest_asyncio
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_posted_journal_entry, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

YEAR_END = date(2026, 12, 31)
IMMUTABLE = "year-end closing is immutable"


class ClosedYear:
  """A year whose closing_entry_id names a posted year_end entry (voucher 1)."""

  def __init__(self, session: AsyncSession, seed: Seeded) -> None:
    self.session = session
    self.seed = seed
    self.vouchers = 0

  async def post(self, source_type: str, *, on: date = YEAR_END) -> UUID:
    self.vouchers += 1
    return await insert_posted_journal_entry(self.session, self.seed, voucher_number=self.vouchers, entry_date=on, source_type=source_type)

  async def reverse(self, entry_id: UUID) -> None:
    await self.session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})

  async def storno(self, entry_id: UUID) -> UUID:
    self.vouchers += 1
    return await insert_posted_journal_entry(
      self.session,
      self.seed,
      voucher_number=self.vouchers,
      entry_date=YEAR_END,
      description="Makulering",
      source_type="storno",
      reverses_id=entry_id,
      lines=[Line("3001", debit_amount=1000), Line("1930", credit_amount=1000)],
    )

  async def link(self, entry_id: UUID | None) -> None:
    await self.session.execute(text("UPDATE fiscal_periods SET closing_entry_id = :e WHERE id = :p"), {"e": entry_id, "p": self.seed.fiscal_period_id})

  async def linked(self) -> UUID | None:
    linked: UUID | None = await scalar(self.session, "SELECT closing_entry_id FROM fiscal_periods WHERE id = :p", p=self.seed.fiscal_period_id)
    return linked


@pytest_asyncio.fixture
async def year(session: AsyncSession) -> ClosedYear:
  return ClosedYear(session, await seed_company(session))


@pytest_asyncio.fixture
async def closing(year: ClosedYear) -> UUID:
  entry_id = await year.post("year_end")
  await year.link(entry_id)
  return entry_id


async def test_blocks_detaching_a_posted_closing_entry(year: ClosedYear, closing: UUID) -> None:
  async with refused(year.session, IMMUTABLE):
    await year.link(None)
  assert await year.linked() == closing


async def test_blocks_detaching_when_status_is_reversed_but_no_storno_chain_exists(year: ClosedYear, closing: UUID) -> None:
  await year.reverse(closing)
  async with refused(year.session, IMMUTABLE):
    await year.link(None)


async def test_blocks_the_escape_hatch_when_the_storno_is_not_posted(year: ClosedYear, closing: UUID) -> None:
  await year.reverse(closing)
  storno = await insert_draft_journal_entry(year.session, year.seed, entry_date=YEAR_END, source_type="storno")
  await year.session.execute(text("UPDATE journal_entries SET reverses_id = :e, status = 'cancelled' WHERE id = :id"), {"e": closing, "id": storno})
  async with refused(year.session, IMMUTABLE):
    await year.link(None)


async def test_blocks_replacing_a_reversed_closing_entry_with_a_non_year_end_entry(year: ClosedYear, closing: UUID) -> None:
  await year.reverse(closing)
  await year.storno(closing)
  manual = await year.post("manual")
  async with refused(year.session, "must reference a posted year_end entry"):
    await year.link(manual)


async def test_allows_detaching_once_the_closing_entry_is_reversed_with_a_posted_storno(year: ClosedYear, closing: UUID) -> None:
  await year.reverse(closing)
  await year.storno(closing)
  await year.link(None)
  assert await year.linked() is None


async def test_still_allows_setting_closing_entry_id_from_null(year: ClosedYear, closing: UUID) -> None:
  """A normal year-end run, here after an undo."""
  await year.reverse(closing)
  await year.storno(closing)
  await year.link(None)
  rerun = await year.post("year_end")
  await year.link(rerun)
  assert await year.linked() == rerun


async def test_allows_replacing_a_properly_reversed_closing_entry_with_a_posted_year_end_entry(year: ClosedYear, closing: UUID) -> None:
  """A re-run without detaching first."""
  await year.reverse(closing)
  await year.storno(closing)
  replacement = await year.post("year_end")
  await year.link(replacement)
  assert await year.linked() == replacement


async def test_opening_balance_immutability_is_unchanged(year: ClosedYear, closing: UUID) -> None:
  opening = await year.post("opening_balance", on=date(2026, 1, 1))
  period = {"p": year.seed.fiscal_period_id}
  await year.session.execute(
    text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :p"), period | {"e": opening}
  )
  async with refused(year.session, "opening balances are immutable"):
    await year.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = NULL WHERE id = :p"), period)
