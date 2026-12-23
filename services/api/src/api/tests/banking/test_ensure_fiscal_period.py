"""Port of src/lib/transactions/__tests__/ensure-fiscal-period.chain.test.ts (16) and ensure-fiscal-period.tool.test.ts
(6): the bank door's räkenskapsår. Once a company has recorded years the next one chains from them, and
fiscal_year_start_month only fills what nothing records (some companies have a settings month out of step with their
recorded year).

Both suites run against real Postgres here: the TS chain cases read a mocked client's writes, these the stored
fiscal_periods rows, so the triggers that keep the law (BFL 3 kap.) have their say too. Every case that creates a year is
strict behind_pin on categorize-core.ts (banking.delta.17, on bookkeeping's missing_fiscal_years,
scheduled_fiscal_year and insert_fiscal_year_after).
"""

from datetime import date
from typing import NamedTuple
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.categorize_core_world import behind_categorize_core, set_settings
from api.tests.banking.conftest import replica
from api.tests.ledger.conftest import insert_period
from api.transactions import categorize_core as core_module
from api.transactions.categorize_core import ensure_fiscal_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

mints = behind_categorize_core("ensureFiscalPeriod chains the missing years from the recorded ones")


class Year(NamedTuple):
  name: str
  start: str
  end: str
  previous: str | None
  is_closed: bool


class Books:
  """A company's recorded years, written as they stand (triggers off), and what ensure_fiscal_period adds to them."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.recorded: dict[str, UUID] = {}

  async def record(self, start: str, end: str, *, is_closed: bool = False) -> str:
    async with replica(self.session):
      period = await insert_period(self.session, self.company, self.user.id, start=date.fromisoformat(start), end=date.fromisoformat(end))
      if is_closed:
        await self.session.execute(text("UPDATE fiscal_periods SET is_closed = true WHERE id = :id"), {"id": period})
    self.recorded[start] = period
    return str(period)

  async def ensure(self, day: str, settings_month: int) -> bool:
    return await ensure_fiscal_period(self.session, self.user.id, self.company, day, settings_month)

  async def years(self) -> list[Year]:
    rows = await self.session.execute(
      text(
        "SELECT name, period_start::text, period_end::text, previous_period_id::text, is_closed FROM fiscal_periods WHERE company_id = :c ORDER BY period_start"
      ),
      {"c": self.company},
    )
    return [Year(*row) for row in rows]

  async def created(self) -> list[Year]:
    return [y for y in await self.years() if y.start not in self.recorded]

  async def previous_of(self, start: str) -> str | None:
    return next(y.previous for y in await self.years() if y.start == start)


def dates(years: list[Year]) -> list[tuple[str, str]]:
  return [(y.start, y.end) for y in years]


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User) -> Books:
  await set_settings(session, company, entity_type="aktiebolag")
  return Books(session, company, user)


class TestChainsFromTheRecordedYears:
  @mints
  async def test_takes_the_next_year_from_the_latest_one_when_the_settings_month_is_out_of_step(self, books: Books) -> None:
    fy = await books.record("2025-07-01", "2026-06-30")
    assert await books.ensure("2026-08-05", 1) is True
    assert await books.created() == [Year("Räkenskapsår 2026/2027", "2026-07-01", "2027-06-30", fy, False)]

  @mints
  async def test_leaves_no_gap_for_a_date_past_the_calendar_year_the_setting_names(self, books: Books) -> None:
    await books.record("2025-07-01", "2026-06-30")
    await books.ensure("2027-01-05", 1)
    assert dates(await books.created()) == [("2026-07-01", "2027-06-30")]

  @mints
  async def test_reads_a_recorded_calendar_year_over_a_settings_month_that_says_otherwise(self, books: Books) -> None:
    await books.record("2026-01-01", "2026-12-31")
    await books.ensure("2027-01-05", 9)
    assert dates(await books.created()) == [("2027-01-01", "2027-12-31")]

  @mints
  async def test_follows_a_short_first_year_with_a_whole_one(self, books: Books) -> None:
    await books.record("2025-03-10", "2026-01-31")
    await books.ensure("2026-02-03", 1)
    assert dates(await books.created()) == [("2026-02-01", "2027-01-31")]

  @mints
  async def test_creates_every_year_up_to_the_date_so_the_chain_has_no_hole(self, books: Books) -> None:
    fy = await books.record("2023-01-01", "2023-12-31")
    await books.ensure("2025-03-10", 1)
    created = await books.created()
    assert dates(created) == [("2024-01-01", "2024-12-31"), ("2025-01-01", "2025-12-31")]
    assert created[0].previous == fy
    assert created[1].previous is not None

  @mints
  async def test_fills_a_gap_between_two_years_up_to_the_next_one(self, books: Books) -> None:
    await books.record("2023-01-01", "2023-12-31")
    await books.record("2025-01-01", "2025-12-31")
    await books.ensure("2024-05-05", 7)
    assert dates(await books.created()) == [("2024-01-01", "2024-12-31")]
    # The year after it now follows it, as every other door leaves the chain.
    assert await books.previous_of("2025-01-01") is not None

  @mints
  async def test_writes_nothing_for_a_date_in_a_closed_year_the_booking_meets_its_lock(self, books: Books) -> None:
    await books.record("2025-07-01", "2026-06-30", is_closed=True)
    assert await books.ensure("2026-03-01", 1) is True
    assert await books.created() == []

  async def test_never_mints_a_year_for_a_date_before_the_first_one(self, books: Books) -> None:
    await books.record("2026-05-12", "2026-12-31")
    assert await books.ensure("2026-03-10", 1) is True
    assert await books.created() == []

  async def test_stops_at_a_date_too_far_ahead_to_be_a_real_one(self, books: Books) -> None:
    await books.record("2026-01-01", "2026-12-31")
    assert await books.ensure("2099-03-10", 1) is False
    assert await books.created() == []


class TestWithNothingRecorded:
  @mints
  async def test_fills_from_the_settings_month(self, books: Books) -> None:
    await books.ensure("2026-03-05", 7)
    (created,) = await books.created()
    assert (created.start, created.end, created.previous) == ("2025-07-01", "2026-06-30", None)

  @mints
  async def test_gives_a_calendar_year_on_a_calendar_setting(self, books: Books) -> None:
    await books.ensure("2026-03-05", 1)
    assert dates(await books.created()) == [("2026-01-01", "2026-12-31")]

  @mints
  async def test_does_not_take_a_day_out_of_the_first_of_a_month_in_a_zone_west_of_greenwich(self, books: Books) -> None:
    await books.ensure("2026-07-01", 7)
    assert dates(await books.created()) == [("2026-07-01", "2027-06-30")]


class TestInAnEnskildFirma:
  @mints
  async def test_chains_a_calendar_year_onto_a_calendar_year(self, books: Books) -> None:
    await set_settings(books.session, books.company, entity_type="enskild_firma")
    await books.record("2026-01-01", "2026-12-31")
    await books.ensure("2027-02-01", 1)
    assert dates(await books.created()) == [("2027-01-01", "2027-12-31")]

  @behind_categorize_core("resolveCategorizeContext reads the company a decision is made in")
  async def test_reads_january_whatever_the_settings_month_says(self, books: Books) -> None:
    async with replica(books.session):
      await set_settings(books.session, books.company, entity_type="enskild_firma", fiscal_year_start_month=9, vat_registered=True)
    resolved = await core_module.resolve_categorize_context(books.session, books.company, {"is_business": True, "category": "expense_other"})  # type: ignore[attr-defined]
    assert resolved["ok"] is True
    assert resolved["context"]["fiscalYearStartMonth"] == 1


class TestAcrossAHoleWiderThanAYear:
  @mints
  async def test_fills_from_the_left_edge_up_to_the_date_the_rest_of_the_hole_stays(self, books: Books) -> None:
    fy = await books.record("2022-01-01", "2022-12-31")
    await books.record("2026-01-01", "2026-12-31")
    await books.ensure("2024-05-05", 1)
    created = await books.created()
    assert dates(created) == [("2023-01-01", "2023-12-31"), ("2024-01-01", "2024-12-31")]
    assert created[0].previous == fy
    assert await books.previous_of("2026-01-01") is None

  @mints
  async def test_caps_the_last_year_at_the_next_recorded_one(self, books: Books) -> None:
    await books.record("2023-01-01", "2023-12-31")
    await books.record("2025-07-01", "2026-06-30")
    await books.ensure("2025-03-01", 1)
    assert dates(await books.created()) == [("2024-01-01", "2024-12-31"), ("2025-01-01", "2025-06-30")]
    assert await books.previous_of("2025-07-01") is not None


class TestAgainstTheRealConstraints:
  """ensure-fiscal-period.tool.test.ts. The previous pin's upsert named a conflict target no unique constraint matches
  (42P10), so categorizing a bank row into a year with no räkenskapsår failed to create it on every booking path."""

  @mints
  async def test_creates_the_missing_next_calendar_year(self, books: Books) -> None:
    await books.record("2026-01-01", "2026-12-31")
    assert await books.ensure("2027-03-15", 1) is True
    assert [(y.name, y.start, y.end, y.is_closed) for y in await books.created()] == [("Räkenskapsår 2027", "2027-01-01", "2027-12-31", False)]
    assert dates(await books.years())[0] == ("2026-01-01", "2026-12-31")

  @mints
  async def test_creates_a_missing_broken_fiscal_year_once_however_often_it_is_asked(self, books: Books) -> None:
    await books.record("2025-07-01", "2026-06-30")
    assert await books.ensure("2026-09-01", 7) is True
    assert await books.ensure("2027-02-01", 7) is True
    assert [(y.name, y.start, y.end) for y in await books.years()] == [
      ("2025", "2025-07-01", "2026-06-30"),
      ("Räkenskapsår 2026/2027", "2026-07-01", "2027-06-30"),
    ]

  @mints
  async def test_chains_from_the_recorded_year_when_the_settings_month_is_out_of_step(self, books: Books) -> None:
    fy = await books.record("2025-07-01", "2026-06-30")
    assert await books.ensure("2026-08-05", 1) is True
    assert dates(await books.years()) == [("2025-07-01", "2026-06-30"), ("2026-07-01", "2027-06-30")]
    assert await books.previous_of("2026-07-01") == fy

  @mints
  async def test_fills_a_hole_wider_than_a_year_up_to_the_date_year_by_year(self, books: Books) -> None:
    await books.record("2022-01-01", "2022-12-31")
    await books.record("2026-01-01", "2026-12-31")
    assert await books.ensure("2024-05-05", 1) is True
    assert [y.start for y in await books.years()] == ["2022-01-01", "2023-01-01", "2024-01-01", "2026-01-01"]

  async def test_answers_false_for_an_enskild_firma_on_broken_years_the_database_refuses_the_next_one(self, books: Books) -> None:
    await set_settings(books.session, books.company, entity_type="enskild_firma")
    await books.record("2024-09-01", "2025-08-31")
    assert await books.ensure("2025-10-01", 1) is False
    assert await books.created() == []

  @mints
  async def test_leaves_a_closed_year_with_the_same_dates_untouched(self, books: Books) -> None:
    await books.record("2026-01-01", "2026-12-31", is_closed=True)
    assert await books.ensure("2026-05-01", 1) is True
    assert await books.years() == [Year("2026", "2026-01-01", "2026-12-31", None, True)]
