"""Port of deadline-generator.test.ts, last part: helårsmoms follows the EU trade recorded from the books. The two cases
about a database without vat_eu_trade_fiscal_years have no counterpart: migrations run first (tax.api.01)."""

from collections.abc import Callable
from uuid import UUID

import pytest
from api.tax import deadline_generator
from api.tax.deadline_config import DeadlineFiscalYear
from api.tax.deadline_generator import (
  SessionOpener,
  align_yearly_vat_deadlines_with_books,
  backfill_missing_tax_deadlines,
  find_settings_missing_upcoming_deadlines,
  find_settings_with_stale_upcoming_deadlines,
  helarsmoms_settled_by_open_rows,
)
from api.tests.tax.conftest import Clock, Database
from api.tests.tax.deadline_generator_world import SETTINGS, Books, Row, World, changed, columns_of, rows_for, stored_rows, yearly
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

# An enskild firma, helårsmoms, the setting "Handel med andra EU-länder" off, on 14 November 2026. Without EU trade its
# 2026 VAT is due with the income return (12 May 2027), with EU trade on 26 February 2027.
EF_YEARLY = changed(
  SETTINGS,
  entity_type="enskild_firma",
  moms_period="yearly",
  pays_salaries=False,
  preliminary_tax_monthly=None,
  fiscal_years=[],
  salaried_employee_since=None,
)
EF_WITH_TRADE = changed(EF_YEARLY, vat_has_eu_trade=True)
# An aktiebolag whose räkenskapsår ends in October: with EU trade its helårsmoms is due on 26 December 2026 (a Saturday, so
# 28 December), a calendar year before the date without it.
AB_OCTOBER = changed(
  SETTINGS,
  moms_period="yearly",
  pays_salaries=False,
  fiscal_year_start_month=11,
  fiscal_years=[{"start": "2025-11-01", "end": "2026-10-31"}],
  salaried_employee_since=None,
)
EARLIER, LATER = "2026:2027-02-26", "2026:2027-05-12"
AFTER_THE_EARLIER_DATE = "2027-03-05T12:00:00Z"


@pytest.fixture(autouse=True)
def on_14_november(clock: Clock) -> None:
  clock.at("2026-11-14T12:00:00Z")


def of_2026(rows: list[Row]) -> list[str]:
  return [row for row in yearly(rows) if row.startswith("2026:")]


def later_row(company_id: UUID | str = "company-1") -> Row:
  [row] = rows_for(str(company_id), ["moms_yearly:2026:2027-05-12"])
  return row


@pytest.mark.asyncio
class TestTheGenerator:
  async def test_dates_a_period_recorded_with_eu_trade_by_the_earlier_date(self, world: World, company: UUID) -> None:
    await world.recorded(company, "2026-12")
    assert yearly(await world.generate(company, EF_YEARLY)) == [EARLIER]

  async def test_keeps_the_date_of_the_setting_when_nothing_is_recorded(self, world: World, company: UUID) -> None:
    assert yearly(await world.generate(company, EF_YEARLY)) == [LATER]

  async def test_never_reads_the_books_itself(self, world: World, books: Books, company: UUID) -> None:
    await world.recorded(company, "2026-12")
    await world.generate(company, EF_YEARLY)
    assert books.reads == []

  async def test_reads_no_recorded_periods_when_the_setting_says_eu_trade_or_the_company_files_monthly(self, world: World, company: UUID) -> None:
    await world.recorded(company, "2026-12")
    for settings, reads in ((EF_WITH_TRADE, 0), (changed(EF_YEARLY, moms_period="monthly"), 0), (EF_YEARLY, 1)):
      await world.generate(company, settings)
      assert world.reads_of("vat_eu_trade_fiscal_years") == reads

  async def test_replaces_nothing_when_the_recorded_periods_cannot_be_read(
    self, world: World, company: UUID, broken_statement: Callable[[str], None]
  ) -> None:
    broken_statement("FROM vat_eu_trade_fiscal_years")
    with pytest.raises(DBAPIError):
      await world.generate(company, EF_YEARLY)
    assert world.replacements == []

  async def test_keys_an_enskild_firma_on_recorded_broken_years_by_the_calendar_year_it_declares(self, world: World, company: UUID) -> None:
    await world.recorded(company, "2026-12")
    broken = [{"start": "2025-09-01", "end": "2026-08-31"}, {"start": "2026-09-01", "end": "2027-08-31"}]
    assert yearly(await world.generate(company, changed(EF_YEARLY, fiscal_years=broken))) == [EARLIER]

  async def test_moves_a_period_whose_eu_trade_date_falls_in_the_calendar_year_before_its_later_date(self, world: World, company: UUID) -> None:
    async def ended_in_october() -> list[str]:
      return [row for row in yearly(await world.generate(company, AB_OCTOBER)) if row.startswith("2025/2026:")]

    [later] = await ended_in_october()
    assert later > "2025/2026:2027"
    await world.recorded(company, "2026-10")
    assert await ended_in_october() == ["2025/2026:2026-12-28"]

  async def test_keeps_the_row_ahead_of_a_period_that_already_has_one_next_to_an_overdue_row(self, world: World, db: Database, company: UUID) -> None:
    # What turning the setting off after the earlier date left before this rule.
    world.clock.at(AFTER_THE_EARLIER_DATE)
    await db.system_deadline(company, "moms_yearly", "2026", "2027-02-26", status="overdue")
    await db.system_deadline(company, "moms_yearly", "2026", "2027-05-12")
    assert LATER in yearly(await world.generate(company, EF_YEARLY))


@pytest.mark.asyncio
class TestOnceARecordedPeriodsEarlierDateHasPassed:
  @pytest.fixture(autouse=True)
  def on_1_march(self, on_14_november: None, clock: Clock) -> None:
    clock.at("2027-03-01T12:00:00Z")

  async def test_keeps_its_open_row_on_the_later_date_instead_of_replacing_it_by_none(self, world: World, db: Database, company: UUID) -> None:
    # Recorded, but the row was never moved: a failed regeneration, a row filed and then unmarked, a revert.
    await world.recorded(company, "2026-12")
    await db.system_deadline(company, "moms_yearly", "2026", "2027-05-12")
    assert LATER in yearly(await world.generate(company, EF_YEARLY))

  async def test_writes_no_second_row_when_its_row_is_on_the_earlier_date(self, world: World, db: Database, company: UUID) -> None:
    await world.recorded(company, "2026-12")
    await db.system_deadline(company, "moms_yearly", "2026", "2027-02-26", status="overdue")
    assert of_2026(await world.generate(company, EF_YEARLY)) == []

  async def test_keeps_a_later_row_when_the_setting_is_turned_on_after_the_earlier_date(self, world: World, db: Database, company: UUID) -> None:
    await db.system_deadline(company, "moms_yearly", "2026", "2027-05-12")
    assert LATER in yearly(await world.generate(company, EF_WITH_TRADE))

  async def test_adds_no_later_row_when_the_setting_is_turned_off_after_the_earlier_date(self, world: World, db: Database, company: UUID) -> None:
    await db.system_deadline(company, "moms_yearly", "2026", "2027-02-26", status="overdue")
    assert of_2026(await world.generate(company, EF_YEARLY)) == []


class TestSettledByOpenRows:
  def test_settles_an_enskild_firma_whose_broken_years_were_re_laid_to_the_calendar_year(self) -> None:
    relaid = changed(EF_YEARLY, fiscal_years=[{"start": "2025-09-01", "end": "2026-08-31"}, {"start": "2026-09-01", "end": "2026-12-31"}])
    assert helarsmoms_settled_by_open_rows(relaid, [later_row()], "2027-02-27") == {"2026-12": False}

  def test_leaves_a_label_two_rakenskapsar_share_to_the_plain_answer(self) -> None:
    fiscal_years = [{"start": "2026-03-01", "end": "2027-02-28"}, {"start": "2027-03-01", "end": "2027-08-31"}]
    relaid = changed(SETTINGS, moms_period="yearly", fiscal_year_start_month=9, fiscal_years=fiscal_years)
    open_rows = rows_for("company-1", ["moms_yearly:2026/2027:2027-10-26"])
    assert helarsmoms_settled_by_open_rows(relaid, open_rows, "2027-10-27") is None


def flagged(settings: Row, rows: list[Row]) -> tuple[bool, bool]:
  """Whether the company misses a row, and whether it holds a stale one."""
  return bool(find_settings_missing_upcoming_deadlines([settings], rows)), bool(find_settings_with_stale_upcoming_deadlines([settings], rows))


class TestTheRepairsDetection:
  ROW: Row = {**columns_of(EF_YEARLY), "company_id": "company-1"}
  WITH_RECORD: Row = {**ROW, "eu_trade_fiscal_year_ends": ["2026-12"]}
  RECORDED = changed(EF_YEARLY, eu_trade_fiscal_year_ends=["2026-12"])

  def test_expects_the_recorded_date_so_a_row_on_the_later_date_is_missing_and_stale(self) -> None:
    assert flagged(self.WITH_RECORD, stored_rows("company-1", EF_YEARLY)) == (True, True)
    assert flagged(self.WITH_RECORD, stored_rows("company-1", self.RECORDED)) == (False, False)

  def test_leaves_a_recorded_periods_later_row_alone_once_the_earlier_date_has_passed(self, clock: Clock) -> None:
    clock.at("2027-02-27T12:00:00Z")
    later = stored_rows("company-1", EF_YEARLY)
    assert LATER in yearly(later)
    assert flagged(self.WITH_RECORD, later) == (False, False)

  def test_leaves_the_periods_row_alone_when_the_setting_changes_after_the_earlier_date(self, clock: Clock) -> None:
    clock.at(AFTER_THE_EARLIER_DATE)
    # Turned off after 26 February: the row stays on that date, overdue.
    turned_off = [{**row, "due_date": "2027-02-26"} if row == later_row() else row for row in stored_rows("company-1", EF_YEARLY)]
    assert EARLIER in yearly(turned_off)
    assert flagged(self.ROW, turned_off) == (False, False)
    # Turned on after 26 February: the row stays on 12 May.
    turned_on = [*stored_rows("company-1", EF_WITH_TRADE), later_row()]
    assert flagged({**self.ROW, "vat_has_eu_trade": True}, turned_on) == (False, False)

  def test_leaves_a_period_alone_that_already_has_a_row_ahead_next_to_an_overdue_one(self, clock: Clock) -> None:
    clock.at(AFTER_THE_EARLIER_DATE)
    pair = [*stored_rows("company-1", EF_YEARLY), {**later_row(), "due_date": "2027-02-26"}]
    assert sorted(of_2026(pair)) == [EARLIER, LATER]
    assert flagged(self.ROW, pair) == (False, False)


@pytest.mark.asyncio
class TestTheNightlyRepair:
  async def test_moves_the_row_once_and_then_leaves_the_company_alone(
    self, world: World, db: Database, books: Books, open_session: SessionOpener
  ) -> None:
    [company] = await world.companies(EF_YEARLY, entity_type="enskild_firma")
    await world.hold(company, stored_rows(company, EF_YEARLY))
    await world.recorded(company, "2026-12")
    assert (await backfill_missing_tax_deadlines(open_session)).companies_repaired == 1
    assert (await db.deadlines(company))["moms_yearly:2026"] == "2027-02-26"
    assert (await backfill_missing_tax_deadlines(open_session)).companies_repaired == 0
    assert books.reads == []

  async def test_keeps_that_row_when_the_repair_regenerates_the_company_for_another_reason(
    self, world: World, db: Database, open_session: SessionOpener
  ) -> None:
    world.clock.at(AFTER_THE_EARLIER_DATE)
    [company] = await world.companies(EF_WITH_TRADE, entity_type="enskild_firma")
    rows = [*stored_rows(company, EF_WITH_TRADE), later_row(company)]
    # Another obligation's row is missing: the company is regenerated.
    other = next(row for row in rows if row["tax_deadline_type"] != "moms_yearly")
    await world.hold(company, [row for row in rows if row != other])
    assert (await backfill_missing_tax_deadlines(open_session)).companies_repaired == 1
    assert LATER in yearly(world.replacements[-1]["rows"])
    assert (await db.deadlines(company))["moms_yearly:2026"] == "2027-05-12"

  async def test_never_deletes_the_later_row_of_a_period_recorded_too_late_to_move_it(
    self, world: World, db: Database, open_session: SessionOpener
  ) -> None:
    world.clock.at("2027-02-27T12:00:00Z")
    [company] = await world.companies(EF_YEARLY, entity_type="enskild_firma")
    await world.hold(company, stored_rows(company, EF_YEARLY))
    await world.recorded(company, "2026-12")
    assert (await backfill_missing_tax_deadlines(open_session)).companies_repaired == 0
    assert world.replacements == []
    assert (await db.deadlines(company))["moms_yearly:2026"] == "2027-05-12"


@pytest.mark.asyncio
class TestTheNightlyPass:
  async def test_records_what_it_read_for_each_company_and_moves_the_row_of_the_one_with_eu_trade(
    self, world: World, db: Database, books: Books, open_session: SessionOpener
  ) -> None:
    # The third's setting says EU trade: nothing for the books to move.
    trades, quiet, says_so = made = await world.companies(EF_YEARLY, EF_YEARLY, EF_WITH_TRADE, entity_type="enskild_firma")
    for company in made:
      await world.hold(company, stored_rows(company, EF_YEARLY))
    books.trade[trades] = ["2026-12"]

    result = await align_yearly_vat_deadlines_with_books(open_session)

    assert (result.companies_checked, result.companies_moved, result.companies_not_reached) == (2, 1, 0)
    assert books.periods_read() == [(str(trades), ["2026-12"]), (str(quiet), ["2026-12"])]
    assert [await world.checks(company) for company in made] == [{"2026-12": True}, {"2026-12": False}, {}]
    assert [call["company_id"] for call in world.replacements] == [str(trades)]
    dates = [(await db.deadlines(company))["moms_yearly:2026"] for company in made]
    assert dates == ["2027-02-26", "2027-05-12", "2027-05-12"]
    # A read without EU trade never overwrites a yes.
    async with open_session(str(trades)) as session:
      await deadline_generator.record_eu_trade_checks(session, trades, {"2026-12": False})
    assert await world.checks(trades) == {"2026-12": True}

  async def test_reads_only_the_periods_still_open_started_not_recorded_eu_trade_date_ahead(
    self, world: World, books: Books, open_session: SessionOpener
  ) -> None:
    [company] = await world.companies(EF_YEARLY, entity_type="enskild_firma")
    await align_yearly_vat_deadlines_with_books(open_session)
    # 2025 was due by 26 February 2026 with EU trade: passed. 2027 has not started.
    assert books.reads == [(str(company), [DeadlineFiscalYear(end_year=2026, end_month=12, start="2026-01-01")])]

  async def test_does_not_read_a_period_already_recorded(self, world: World, books: Books, open_session: SessionOpener) -> None:
    [company] = await world.companies(EF_YEARLY, entity_type="enskild_firma")
    await world.recorded(company, "2026-12")
    result = await align_yearly_vat_deadlines_with_books(open_session)
    assert (result.companies_checked, result.companies_moved, result.companies_not_reached) == (0, 0, 0)
    assert (books.reads, world.replacements) == ([], [])

  async def test_reads_a_period_on_its_eu_trade_date_and_moves_the_row_to_that_day(
    self, world: World, db: Database, books: Books, open_session: SessionOpener
  ) -> None:
    world.clock.at("2027-02-26T12:00:00Z")
    [company] = await world.companies(EF_YEARLY, entity_type="enskild_firma")
    await world.hold(company, stored_rows(company, EF_YEARLY))
    books.trade[company] = ["2026-12"]
    assert (await align_yearly_vat_deadlines_with_books(open_session)).companies_moved == 1
    assert (await db.deadlines(company))["moms_yearly:2026"] == "2027-02-26"

  async def test_takes_the_companies_read_longest_ago_first_never_read_before_all(
    self, world: World, books: Books, open_session: SessionOpener
  ) -> None:
    recently, long_ago, never = await world.companies(EF_YEARLY, EF_YEARLY, EF_YEARLY, entity_type="enskild_firma")
    await world.recorded(recently, "2026-12", has_eu_trade=False, checked_at="2026-11-13T02:00:00Z")
    await world.recorded(long_ago, "2026-12", has_eu_trade=False, checked_at="2026-11-01T02:00:00Z")
    await align_yearly_vat_deadlines_with_books(open_session)
    assert books.periods_read() == [(str(company), ["2026-12"]) for company in (never, long_ago, recently)]

  async def test_records_an_aktiebolag_year_whose_eu_trade_date_falls_in_the_calendar_year_before_its_later_date(
    self, world: World, db: Database, books: Books, open_session: SessionOpener
  ) -> None:
    [company] = await world.companies(AB_OCTOBER)
    await db.fiscal_period(company, "2025-11-01", "2026-10-31")
    await world.hold(company, stored_rows(company, AB_OCTOBER))
    books.trade[company] = ["2026-10"]
    assert (await align_yearly_vat_deadlines_with_books(open_session)).companies_moved == 1
    # The year that ended and the one running since 1 November.
    assert books.periods_read() == [(str(company), ["2026-10", "2027-10"])]
    assert await world.checks(company) == {"2026-10": True, "2027-10": False}
    assert (await db.deadlines(company))["moms_yearly:2025/2026"] == "2026-12-28"

  async def test_counts_a_company_whose_read_fails_as_read_so_it_does_not_go_first_every_night(
    self, world: World, books: Books, open_session: SessionOpener
  ) -> None:
    [company] = await world.companies(EF_YEARLY, entity_type="enskild_firma")
    books.error = RuntimeError("canceling statement due to statement timeout")
    result = await align_yearly_vat_deadlines_with_books(open_session)
    assert (result.companies_checked, result.companies_moved, result.companies_not_reached) == (1, 0, 0)
    assert await world.checks(company) == {"2026-12": False}

  async def test_reads_nothing_when_its_budget_is_already_spent(self, world: World, books: Books, open_session: SessionOpener) -> None:
    await world.companies(EF_YEARLY, entity_type="enskild_firma")
    world.statements.clear()
    result = await align_yearly_vat_deadlines_with_books(open_session, deadline=world.now_ms - 1)
    assert (result.companies_checked, result.companies_moved, result.companies_not_reached) == (0, 0, 0)
    assert world.statements == []

  async def test_starts_no_company_after_its_deadline_and_counts_the_ones_left(
    self, world: World, books: Books, open_session: SessionOpener, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await world.companies(EF_YEARLY, EF_YEARLY, entity_type="enskild_firma")
    # The budget runs out while the räkenskapsår are read: no company is started.
    fetch = deadline_generator._fetch_fiscal_years

    async def slow_fetch(session: AsyncSession) -> object:
      world.now_ms += 60_000
      return await fetch(session)

    monkeypatch.setattr(deadline_generator, "_fetch_fiscal_years", slow_fetch)
    result = await align_yearly_vat_deadlines_with_books(open_session, deadline=world.now_ms + 30_000)
    assert (result.companies_checked, result.companies_moved, result.companies_not_reached) == (0, 0, 2)
    assert books.reads == []
