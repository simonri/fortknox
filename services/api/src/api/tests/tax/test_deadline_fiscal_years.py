"""Yearly deadlines come from the company's real räkenskapsår (fiscal_periods), and no monthly or quarterly declaration
is due for a period before a mid-month first year begins: port of deadline-fiscal-years.test.ts. The nightly repair runs
against the database."""

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.tax.deadline_config import (
  CompanySettingsForDeadlines,
  DeadlineFiscalYear,
  FiscalYearForDeadlines,
  fiscal_year_end_month_in,
  fiscal_year_end_month_on,
  fiscal_year_for_deadlines,
  fiscal_years_ending_in,
)
from api.tax.deadline_generator import (
  SessionOpener,
  backfill_missing_tax_deadlines,
  find_settings_missing_upcoming_deadlines,
  find_settings_with_stale_upcoming_deadlines,
  get_expected_upcoming_deadline_keys,
  to_deadline_settings,
)
from api.tests.tax.conftest import Clock, Database
from api.tests.tax.deadline_settings_helpers import make_settings as base_settings
from api.tests.tenancy.conftest import make_company


def make_settings(**overrides: Any) -> CompanySettingsForDeadlines:
  return base_settings(**{"preliminary_tax_monthly": None, **overrides})


def fy(start: str, end: str) -> FiscalYearForDeadlines:
  return {"start": start, "end": end}


def ending(end_year: int, end_month: int, start: str) -> DeadlineFiscalYear:
  return DeadlineFiscalYear(end_year=end_year, end_month=end_month, start=start)


def day(year: int, month: int, day_of_month: int) -> datetime:
  return datetime(year, month, day_of_month, 11, tzinfo=UTC)


# The reported shape: an AB registered mid-October with its first räkenskapsår extended to the end of the following year,
# quarterly moms.
EXTENDED_FIRST_YEAR = [fy("2026-10-12", "2027-12-31")]
DECLARED_FIRST_YEAR: list[FiscalYearForDeadlines] = [{"start": "2026-04-01", "end": "2026-12-31", "declared_first": True}]
# The five rows that company had stored.
GHOST_ROWS = [
  "moms_quarterly:2026-Q3:2026-11-12",
  "moms_quarterly:2026-Q4:2027-02-12",
  "arsstamma:2026:2027-06-30",
  "arsredovisning:2026:2027-08-02",
  "inkomstdeklaration_ab:2026:2027-08-02",
]


def keys(settings: CompanySettingsForDeadlines, years: list[int], from_date: datetime) -> list[str]:
  return sorted(get_expected_upcoming_deadline_keys(settings, years, from_date))


def rows_for(company_id: str, key_list: Iterable[str], **overrides: Any) -> list[dict[str, Any]]:
  rows = []
  for key in key_list:
    tax_deadline_type, tax_period, due_date = key.split(":")
    row = {"company_id": company_id, "tax_deadline_type": tax_deadline_type, "tax_period": tax_period, "due_date": due_date}
    rows.append({**row, "is_completed": False, "dismissed_at": None, **overrides})
  return rows


class TestFiscalYearsEndingIn:
  def test_is_the_twelve_month_schedule_when_no_fiscal_period_is_recorded(self) -> None:
    assert fiscal_years_ending_in([2026], make_settings(fiscal_years=[])) == [ending(2026, 12, "2026-01-01")]
    assert fiscal_years_ending_in([2026], make_settings(fiscal_years=[], fiscal_year_start_month=5)) == [ending(2026, 4, "2025-05-01")]

  def test_has_no_year_ending_inside_an_extended_first_rakenskapsar_nor_before_it(self) -> None:
    settings = make_settings(fiscal_years=EXTENDED_FIRST_YEAR)
    assert fiscal_years_ending_in([2025, 2026, 2027], settings) == [ending(2027, 12, "2026-10-12")]

  def test_continues_on_the_twelve_month_schedule_after_the_last_recorded_year(self) -> None:
    assert fiscal_years_ending_in([2028], make_settings(fiscal_years=EXTENDED_FIRST_YEAR)) == [ending(2028, 12, "2028-01-01")]

  def test_keeps_a_short_first_rakenskapsar_and_drops_the_year_before_it(self) -> None:
    settings = make_settings(fiscal_years=[fy("2026-03-10", "2026-12-31")])
    assert fiscal_years_ending_in([2025, 2026], settings) == [ending(2026, 12, "2026-03-10")]

  def test_keeps_the_year_before_a_first_recorded_one_that_starts_on_the_1st(self) -> None:
    # Books kept elsewhere.
    calendar = make_settings(fiscal_years=[fy("2026-01-01", "2026-12-31")])
    assert fiscal_years_ending_in([2025, 2026], calendar) == [ending(2025, 12, "2025-01-01"), ending(2026, 12, "2026-01-01")]
    broken = make_settings(fiscal_year_start_month=5, fiscal_years=[fy("2026-05-01", "2027-04-30")])
    assert fiscal_years_ending_in([2026, 2027], broken) == [ending(2026, 4, "2025-05-01"), ending(2027, 4, "2026-05-01")]

  def test_has_no_year_before_a_first_rakenskapsar_the_company_declared_even_one_starting_on_the_1st(self) -> None:
    settings = make_settings(fiscal_year_start_month=1, fiscal_years=DECLARED_FIRST_YEAR)
    assert fiscal_years_ending_in([2025, 2026], settings) == [ending(2026, 12, "2026-04-01")]

  def test_chains_the_years_after_the_last_recorded_one_whatever_the_settings_month_says(self) -> None:
    # A June year on record, a stale January in settings: no short year July-December appears, the next runs July-June.
    settings = make_settings(fiscal_year_start_month=1, fiscal_years=[fy("2025-07-01", "2026-06-30")])
    assert fiscal_years_ending_in([2026, 2027, 2028], settings) == [
      ending(2026, 6, "2025-07-01"),
      ending(2027, 6, "2026-07-01"),
      ending(2028, 6, "2027-07-01"),
    ]

  def test_needs_a_recorded_year_to_re_lay_the_rakenskapsar_a_settings_month_alone_moves_nothing(self) -> None:
    recorded = [fy("2025-01-01", "2025-12-31")]
    assert fiscal_years_ending_in([2026], make_settings(fiscal_year_start_month=7, fiscal_years=recorded)) == [ending(2026, 12, "2026-01-01")]
    relaid = make_settings(fiscal_year_start_month=7, fiscal_years=[*recorded, fy("2026-01-01", "2026-06-30")])
    assert fiscal_years_ending_in([2026], relaid) == [ending(2026, 6, "2026-01-01")]

  def test_chains_across_a_gap_and_a_year_that_would_run_into_the_next_one_never_existed(self) -> None:
    recorded = [fy("2023-07-01", "2024-06-30"), fy("2025-07-01", "2026-06-30"), fy("2027-01-01", "2027-12-31")]
    assert fiscal_years_ending_in([2024, 2025, 2026], make_settings(fiscal_year_start_month=1, fiscal_years=recorded)) == [
      ending(2024, 6, "2023-07-01"),
      ending(2025, 6, "2024-07-01"),
      ending(2026, 6, "2025-07-01"),
    ]

  def test_fills_a_gap_between_recorded_years(self) -> None:
    settings = make_settings(fiscal_years=[fy("2024-01-01", "2024-12-31"), fy("2026-01-01", "2026-12-31")])
    assert fiscal_years_ending_in([2025], settings) == [ending(2025, 12, "2025-01-01")]


# An enskild firma imported on years 1 September to 31 August. The generator labels its helårsmoms by the calendar year,
# so the key has to as well.
BROKEN_ENSKILD_FIRMA = make_settings(entity_type="enskild_firma", fiscal_years=[fy("2024-09-01", "2025-08-31"), fy("2025-09-01", "2026-08-31")])


class TestFiscalYearEndMonthIn:
  def test_reads_the_recorded_year_over_the_settings_month_and_the_chain_after_it(self) -> None:
    recorded = make_settings(fiscal_year_start_month=1, fiscal_years=[fy("2025-07-01", "2026-06-30")])
    assert fiscal_year_end_month_in(2026, recorded) == 6
    assert fiscal_year_end_month_in(2028, recorded) == 6

  def test_takes_the_later_year_when_an_omlaggning_ends_two_in_one_calendar_year(self) -> None:
    relaid = make_settings(fiscal_years=[fy("2026-01-01", "2026-06-30"), fy("2026-07-01", "2026-12-31")])
    assert fiscal_year_end_month_in(2026, relaid) == 12

  def test_falls_back_on_the_settings_month_when_no_year_ends_in_the_calendar_year(self) -> None:
    assert fiscal_year_end_month_in(2026, make_settings(fiscal_year_start_month=7, fiscal_years=EXTENDED_FIRST_YEAR)) == 6

  def test_is_the_settings_month_alone_with_nothing_recorded_december_without_one(self) -> None:
    assert fiscal_year_end_month_in(2026, make_settings(fiscal_year_start_month=5, fiscal_years=[])) == 4
    assert fiscal_year_end_month_in(2026, {}) == 12

  def test_is_december_for_a_form_bound_to_the_calendar_year_whatever_a_stored_year_says(self) -> None:
    assert fiscal_year_end_month_in(2026, BROKEN_ENSKILD_FIRMA) == 12


class TestFiscalYearEndMonthOn:
  def test_reads_the_year_running_on_the_day(self) -> None:
    recorded = make_settings(fiscal_year_start_month=1, fiscal_years=[fy("2025-07-01", "2026-06-30"), fy("2026-07-01", "2026-12-31")])
    assert [fiscal_year_end_month_on(on, recorded) for on in ("2026-03-01", "2026-06-30", "2026-07-01")] == [6, 6, 12]

  def test_reads_the_chain_after_the_last_recorded_year(self) -> None:
    june = make_settings(fiscal_year_start_month=1, fiscal_years=[fy("2025-07-01", "2026-06-30")])
    assert fiscal_year_end_month_on("2026-08-05", june) == 6

  def test_finds_a_year_of_up_to_36_months(self) -> None:
    assert fiscal_year_end_month_on("2024-02-01", make_settings(fiscal_years=[fy("2024-01-01", "2026-06-30")])) == 6

  def test_falls_back_on_the_settings_month_before_the_first_recorded_year(self) -> None:
    later = make_settings(fiscal_year_start_month=5, fiscal_years=[fy("2026-03-14", "2026-12-31")])
    assert fiscal_year_end_month_on("2025-08-01", later) == 4

  def test_is_december_for_a_form_bound_to_the_calendar_year_whatever_a_stored_year_says(self) -> None:
    assert fiscal_year_end_month_on("2026-03-01", BROKEN_ENSKILD_FIRMA) == 12


class TestExtendedFirstYearWithMomsFromMidQuarter:
  october = day(2026, 10, 16)

  def test_shows_only_the_first_real_momsdeklaration_no_obligation_for_a_rakenskapsar_2026(self) -> None:
    # Q4 2026 is the first quarter the company existed in (12 February, SFL 26 kap.). Q1 2027 is outside the six-month
    # recurring horizon on this date and arrives later; the first årsstämma, årsredovisning and INK2 fall in 2028, outside
    # the twelve-month annual horizon.
    assert keys(make_settings(fiscal_years=EXTENDED_FIRST_YEAR), [2026, 2027], self.october) == ["moms_quarterly:2026-Q4:2027-02-12"]

  def test_reproduces_the_five_reported_rows_without_the_recorded_rakenskapsar(self) -> None:
    assert keys(make_settings(fiscal_years=[]), [2026, 2027], self.october) == sorted(GHOST_ROWS)

  def test_dates_the_first_year_end_obligations_from_the_real_end_of_the_extended_year(self) -> None:
    result = keys(make_settings(fiscal_years=EXTENDED_FIRST_YEAR), [2027, 2028], day(2027, 12, 1))
    assert {"arsstamma:2027:2028-06-30", "arsredovisning:2027:2028-07-31", "inkomstdeklaration_ab:2027:2028-08-01"} <= set(result)
    assert not [key for key in result if key.startswith(("arsstamma:2026:", "arsredovisning:2026:", "inkomstdeklaration_ab:2026:"))]

  def test_declares_helarsmoms_once_for_the_whole_extended_year(self) -> None:
    yearly = make_settings(moms_period="yearly", fiscal_years=EXTENDED_FIRST_YEAR)
    assert not [key for key in keys(yearly, [2026, 2027], self.october) if key.startswith("moms_yearly:")]
    assert "moms_yearly:2027:2028-08-17" in keys(yearly, [2027, 2028], day(2027, 12, 1))

  def test_drops_the_monthly_declaration_for_the_month_before_the_company_existed(self) -> None:
    result = keys(make_settings(moms_period="monthly", fiscal_years=EXTENDED_FIRST_YEAR), [2026, 2027], self.october)
    assert not [key for key in result if key.startswith("moms_monthly:2026-09:")]
    # October 2026 is due 12 December, a Saturday: next banking day.
    assert "moms_monthly:2026-10:2026-12-14" in result


class TestShortFirstYear:
  """Registered 10 March 2026, first räkenskapsår shortened to 31 December."""

  settings = make_settings(moms_period="monthly", fiscal_years=[fy("2026-03-10", "2026-12-31")])

  def test_has_no_obligations_for_the_year_before_the_company_existed(self) -> None:
    result = keys(self.settings, [2026, 2027], day(2026, 3, 15))
    assert not [key for key in result if ":2025:" in key or key.startswith("moms_monthly:2026-02:")]
    assert "moms_monthly:2026-03:2026-05-12" in result
    without_periods = keys(make_settings(moms_period="monthly", fiscal_years=[]), [2026, 2027], day(2026, 3, 15))
    assert {"arsstamma:2025:2026-06-30", "moms_monthly:2026-02:2026-04-13"} <= set(without_periods)

  def test_dates_the_short_year_itself_on_the_ordinary_schedule(self) -> None:
    expected = {"arsstamma:2026:2027-06-30", "arsredovisning:2026:2027-08-02", "inkomstdeklaration_ab:2026:2027-08-02"}
    assert expected <= set(keys(self.settings, [2026, 2027], day(2026, 12, 1)))


class TestOrdinaryYearsAreUnchanged:
  def all_types(self, *fiscal_years: FiscalYearForDeadlines, **overrides: Any) -> CompanySettingsForDeadlines:
    enabled = {"preliminary_tax_monthly": 5000, "employer_registered": True, "fyllnadsinbetalning_enabled": True, "kontrolluppgifter_enabled": True}
    return make_settings(**{**enabled, "fiscal_years": list(fiscal_years), **overrides})

  def test_calendar_year_recorded_years_give_exactly_the_twelve_month_schedule(self) -> None:
    recorded = self.all_types(fy("2025-01-01", "2025-12-31"), fy("2026-01-01", "2026-12-31"))
    assert keys(recorded, [2026, 2027], day(2026, 10, 16)) == keys(self.all_types(), [2026, 2027], day(2026, 10, 16))

  def test_calendar_year_onboarded_with_only_the_current_year_still_shows_the_previous_year(self) -> None:
    # A company that kept its books elsewhere until 2026: its 2025 årsstämma, årsredovisning and INK2 are real obligations.
    result = keys(self.all_types(fy("2026-01-01", "2026-12-31")), [2026, 2027], day(2026, 2, 1))
    assert result == keys(self.all_types(), [2026, 2027], day(2026, 2, 1))
    assert {
      "arsstamma:2025:2026-06-30",
      "arsredovisning:2025:2026-07-31",
      "inkomstdeklaration_ab:2025:2026-08-03",
      "fyllnadsinbetalning:2025-rest:2026-05-04",
    } <= set(result)

  def test_broken_year_may_april_recorded_years_give_exactly_the_twelve_month_schedule(self) -> None:
    def schedule(*fiscal_years: FiscalYearForDeadlines) -> list[str]:
      return keys(self.all_types(*fiscal_years, fiscal_year_start_month=5), [2026, 2027], day(2026, 10, 16))

    current = fy("2026-05-01", "2027-04-30")
    assert schedule(fy("2025-05-01", "2026-04-30"), current) == schedule()
    assert schedule(current) == schedule()
    # 31 October 2026 is a Saturday: next banking day.
    assert {"arsstamma:2025/2026:2026-11-02", "arsredovisning:2025/2026:2026-11-30", "inkomstdeklaration_ab:2025/2026:2026-12-01"} <= set(schedule())


class TestFindSettingsWithStaleUpcomingDeadlines:
  company = {"company_id": "company-1", **make_settings(fiscal_years=EXTENDED_FIRST_YEAR)}

  def stale(self, company: dict[str, Any], rows: list[dict[str, Any]]) -> list[Any]:
    return find_settings_with_stale_upcoming_deadlines([company], rows, [2026, 2027], day(2026, 10, 16))

  def missing(self, company: dict[str, Any], rows: list[dict[str, Any]]) -> list[Any]:
    return find_settings_missing_upcoming_deadlines([company], rows, [2026, 2027], day(2026, 10, 16))

  def scheduled(self, company: dict[str, Any]) -> list[dict[str, Any]]:
    return rows_for(company["company_id"], keys(to_deadline_settings(company), [2026, 2027], day(2026, 10, 16)))

  def test_flags_a_company_holding_rows_for_obligations_that_never_existed(self) -> None:
    rows = rows_for("company-1", GHOST_ROWS)
    assert self.stale(self.company, rows) == [self.company]
    # Nothing is missing, which is why a one-sided check never repaired it.
    assert self.missing(self.company, rows) == []

  def test_stops_flagging_once_the_rows_match_the_schedule(self) -> None:
    rows = self.scheduled(self.company)
    assert self.stale(self.company, rows) == []
    assert self.missing(self.company, rows) == []

  def test_leaves_completed_and_dismissed_rows_alone_regeneration_never_replaces_them(self) -> None:
    completed = rows_for("company-1", GHOST_ROWS[2:], is_completed=True)
    dismissed = rows_for("company-1", GHOST_ROWS[:1], dismissed_at="2026-10-16T10:00:00Z")
    current = rows_for("company-1", ["moms_quarterly:2026-Q4:2027-02-12"])
    assert self.stale(self.company, [*completed, *dismissed, *current]) == []

  def test_ignores_past_rows_and_rot_rut_payout_rows_which_regeneration_cannot_reproduce_from_settings(self) -> None:
    held = ["moms_quarterly:2026-Q4:2027-02-12", "moms_quarterly:2026-Q2:2026-08-17", "rot_rut_begaran:2026:2027-02-01"]
    assert self.stale(self.company, rows_for("company-1", held)) == []

  def test_does_not_flag_a_declared_first_year_once_its_rows_match_the_schedule(self) -> None:
    declared = {"company_id": "company-3", **make_settings(employer_registered=True, fiscal_years=DECLARED_FIRST_YEAR)}
    rows = self.scheduled(declared)
    assert rows
    assert self.stale(declared, rows) == []
    assert self.missing(declared, rows) == []

  def test_does_not_flag_an_ordinary_calendar_year_company_whose_rows_match_the_schedule(self) -> None:
    ordinary = {"company_id": "company-2", **make_settings(preliminary_tax_monthly=5000, fiscal_years=[fy("2026-01-01", "2026-12-31")])}
    assert self.stale(ordinary, self.scheduled(ordinary)) == []


@pytest.mark.asyncio
class TestBackfillRowsForObligationsThatNeverExisted:
  async def company_with(self, db: Database, company_id: UUID, start: str, end: str, held: Iterable[str], name: str = "Räkenskapsår 2026") -> UUID:
    settings = {key: value for key, value in make_settings().items() if key != "tax_assessment_notices"}
    await db.settings(company_id, **settings)
    await db.fiscal_period(company_id, start, end, name)
    for key in held:
      await db.system_deadline(company_id, *key.split(":"))
    return company_id

  async def test_regenerates_the_company_holding_ghost_rows_and_leaves_a_matching_company_alone(
    self, open_session: SessionOpener, db: Database, user: User, company: UUID, clock: Clock
  ) -> None:
    clock.at("2026-10-16T10:00:00Z")
    ordinary_keys = keys(make_settings(fiscal_years=[fy("2026-01-01", "2026-12-31")]), [2026, 2027], day(2026, 10, 16))
    await self.company_with(db, company, "2026-10-12", "2027-12-31", GHOST_ROWS)
    ordinary = await make_company(db.session, user, name="Annat AB", active=False)
    await self.company_with(db, ordinary, "2026-01-01", "2026-12-31", ordinary_keys)
    before = await db.rows("deadlines", ordinary)

    result = await backfill_missing_tax_deadlines(open_session)

    assert (result.companies_scanned, result.companies_repaired) == (2, 1)
    assert await db.deadlines(company) == {"moms_quarterly:2026-Q4": "2027-02-12"}
    assert before and await db.rows("deadlines", ordinary) == before

  async def test_regenerates_a_declared_first_year_holding_the_inkomstdeklaration_of_a_year_before_it(
    self, open_session: SessionOpener, db: Database, company: UUID, clock: Clock
  ) -> None:
    clock.at("2026-11-10T11:00:00Z")
    # The rows the schedule wrote while it assumed a year April-March before.
    held = keys(make_settings(fiscal_years=[fy("2026-04-01", "2026-12-31")]), [2026, 2027], day(2026, 11, 10))
    assert "inkomstdeklaration_ab:2025/2026:2026-12-01" in held
    await self.company_with(db, company, "2026-04-01", "2026-12-31", held, name="Första räkenskapsåret 2026")

    result = await backfill_missing_tax_deadlines(open_session)

    assert (result.companies_scanned, result.companies_repaired) == (1, 1)
    # The period's name is what carries the declaration.
    written = await db.deadlines(company)
    assert "inkomstdeklaration_ab:2025/2026" not in written
    assert "inkomstdeklaration_ab:2026" in written


class TestFiscalYearForDeadlines:
  def row(self, name: str | None) -> dict[str, Any]:
    return {"name": name, "period_start": "2026-04-01", "period_end": "2026-12-31"}

  def test_reads_the_name_a_first_rakenskapsar_gets_at_company_creation_as_declared_first(self) -> None:
    assert fiscal_year_for_deadlines(self.row("Första räkenskapsåret 2026")) == DECLARED_FIRST_YEAR[0]
    assert fiscal_year_for_deadlines(self.row("Första räkenskapsåret 2026/2027")).get("declared_first") is True

  def test_reads_every_other_name_a_renamed_first_year_included_as_an_ordinary_year(self) -> None:
    for name in ("Räkenskapsår 2026", "FY 2026", "Mitt första år", None):
      assert fiscal_year_for_deadlines(self.row(name)) == fy("2026-04-01", "2026-12-31")


class TestDeclaredFirstYearThatStartsOnThe1st:
  """An AB whose creator said it is in its first year, April to December, quarterly moms: no räkenskapsår ended in March
  before it."""

  declared = make_settings(fiscal_years=DECLARED_FIRST_YEAR)
  undeclared = make_settings(fiscal_years=[fy("2026-04-01", "2026-12-31")])

  def test_has_no_inkomstdeklaration_for_a_rakenskapsar_before_the_first_one(self) -> None:
    from_date = day(2026, 11, 10)
    assert "inkomstdeklaration_ab:2025/2026:2026-12-01" in keys(self.undeclared, [2026, 2027], from_date)
    result = keys(self.declared, [2026, 2027], from_date)
    assert not [key for key in result if ":2025/2026:" in key]
    assert {"inkomstdeklaration_ab:2026:2027-08-02", "arsredovisning:2026:2027-08-02", "arsstamma:2026:2027-06-30"} <= set(result)

  def test_has_no_momsdeklaration_for_the_quarter_before_the_first_year_began(self) -> None:
    from_date = day(2026, 4, 2)
    assert "moms_quarterly:2026-Q1:2026-05-12" in keys(self.undeclared, [2026, 2027], from_date)
    result = keys(self.declared, [2026, 2027], from_date)
    assert not [key for key in result if key.startswith("moms_quarterly:2026-Q1:")]
    assert "moms_quarterly:2026-Q2:2026-08-17" in result
