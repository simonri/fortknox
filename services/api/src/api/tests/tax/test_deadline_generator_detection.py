"""Port of deadline-generator.test.ts, second part: the expected keys and the repair's detection, the company's real
räkenskapsår, AGI rows from an employee record, the turn of the year and the first förfallodag."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.tax.deadline_config import CompanySettingsForDeadlines
from api.tax.deadline_generator import (
  SessionOpener,
  backfill_missing_tax_deadlines,
  find_settings_missing_upcoming_deadlines,
  find_settings_with_stale_upcoming_deadlines,
  generate_new_year_deadlines,
  get_expected_upcoming_deadline_keys,
  has_tax_relevant_fields,
  should_regenerate_tax_deadlines,
  to_deadline_settings,
)
from api.tests.tax.conftest import Clock, Database
from api.tests.tax.deadline_generator_world import SETTINGS, Row, World, changed, columns_of, dated_key_of, key_of, rows_for, stored_rows

IN_2030 = datetime(2030, 1, 1, 12, tzinfo=UTC)


class TestTheBankingDays:
  def test_keeps_eu_law_deadlines_ioss_on_the_raw_date_even_when_it_is_a_sunday(self) -> None:
    # 2030-03-31 (IOSS for February 2030) is a Sunday; the banking-day adjustment would move it to 2030-04-01.
    keys = get_expected_upcoming_deadline_keys(changed(SETTINGS, ioss_enabled=True), [2030], IN_2030)
    assert "ioss_monthly:2030-02:2030-03-31" in keys
    assert "ioss_monthly:2030-02:2030-04-01" not in keys

  def test_still_shifts_ordinary_skatteverket_deadlines_to_the_next_banking_day(self) -> None:
    # 2030-05-12 is a Sunday.
    keys = get_expected_upcoming_deadline_keys(SETTINGS, [2030], IN_2030)
    assert "f_skatt:2030-05:2030-05-13" in keys
    assert "f_skatt:2030-05:2030-05-12" not in keys

  def test_keeps_an_exact_kvarskatt_notice_date_on_a_sunday(self) -> None:
    notice = {"id": "notice-1", "fiscal_period_name": "2029", "decision_type": "final", "payment_due_date": "2030-03-31"}
    keys = get_expected_upcoming_deadline_keys(changed(SETTINGS, tax_assessment_notices=[notice]), [2030], IN_2030)
    assert "kvarskatt:notice:notice-1:2030-03-31" in keys
    assert "kvarskatt:notice:notice-1:2030-04-01" not in keys


class TestFindSettingsMissingUpcomingDeadlines:
  ROW: Row = {**SETTINGS, "company_id": "company-1"}

  def expected(self) -> set[str]:
    return get_expected_upcoming_deadline_keys(SETTINGS, [2030], IN_2030)

  def f_skatt(self) -> set[str]:
    return {key for key in self.expected() if key.startswith("f_skatt:")}

  def missing(self, settings: list[Row], rows: list[Row]) -> list[Row]:
    return find_settings_missing_upcoming_deadlines(settings, rows, [2030], IN_2030)

  def test_returns_only_companies_missing_at_least_one_expected_obligation(self) -> None:
    second = {**SETTINGS, "company_id": "company-2"}
    assert self.missing([self.ROW, second], rows_for("company-1", self.expected())) == [second]

  def test_repairs_a_company_that_has_f_tax_deadlines_but_is_missing_vat_deadlines(self) -> None:
    assert self.missing([self.ROW], rows_for("company-1", self.f_skatt())) == [self.ROW]

  def test_repairs_a_company_whose_rows_carry_dates_from_a_superseded_schedule(self) -> None:
    stale = [{**row, "due_date": "2030-12-31"} for row in rows_for("company-1", self.expected())]
    assert self.missing([self.ROW], stale) == [self.ROW]

  def test_treats_a_completed_obligation_as_satisfied_even_with_a_superseded_due_date(self) -> None:
    # The generator never replaces completed rows, so flagging one by date would make the repair re-run every day.
    completed = [{**row, "due_date": "2029-01-15"} for row in rows_for("company-1", self.expected(), is_completed=True)]
    assert self.missing([self.ROW], completed) == []

  def test_treats_a_dismissed_obligation_as_satisfied_even_with_a_superseded_due_date(self) -> None:
    # A dismissed row is an explicit opt-out.
    dismissed = [{**row, "due_date": "2029-01-15"} for row in rows_for("company-1", self.expected(), dismissed_at="2029-06-01T00:00:00Z")]
    assert self.missing([self.ROW], dismissed) == []

  def test_still_repairs_missing_pending_obligations_when_other_obligations_are_completed(self) -> None:
    assert self.missing([self.ROW], rows_for("company-1", self.f_skatt(), is_completed=True)) == [self.ROW]


class TestShouldRegenerateTaxDeadlines:
  def test_regenerates_when_a_tax_relevant_field_changed(self) -> None:
    assert should_regenerate_tax_deadlines(True, 42) is True

  def test_regenerates_when_the_company_has_no_system_deadlines_yet(self) -> None:
    # The reported bug: settings were filled at onboarding, so a later save with no tax-field change never generated
    # deadlines and the page stayed empty.
    assert should_regenerate_tax_deadlines(False, 0) is True

  def test_does_not_regenerate_when_nothing_changed_and_deadlines_already_exist(self) -> None:
    assert should_regenerate_tax_deadlines(False, 12) is False


@pytest.mark.asyncio
class TestTheCompanysRealRakenskapsar:
  """crm#1278: an AB registered mid-October 2026 whose first räkenskapsår is extended to 31 December 2027, quarterly moms,
  generated on 16 October 2026."""

  NEW_COMPANY = changed(SETTINGS, moms_period="quarterly", preliminary_tax_monthly=None, pays_salaries=False)

  @pytest.fixture(autouse=True)
  def on_16_october(self, clock: Clock) -> None:
    clock.at("2026-10-16T12:00:00Z")

  async def test_inserts_no_row_for_a_rakenskapsar_or_quarter_that_never_existed(self, world: World, db: Database, company: UUID) -> None:
    await db.fiscal_period(company, "2026-10-12", "2027-12-31")
    rows = await world.generate(company, self.NEW_COMPANY)
    assert [dated_key_of(row) for row in rows] == ["moms_quarterly:2026-Q4:2027-02-12"]

  async def test_keeps_the_twelve_month_schedule_for_a_company_without_recorded_fiscal_periods(self, world: World, company: UUID) -> None:
    rows = await world.generate(company, self.NEW_COMPANY)
    assert sorted(map(key_of, rows)) == [
      "arsredovisning:2026",
      "arsstamma:2026",
      "inkomstdeklaration_ab:2026",
      "moms_quarterly:2026-Q3",
      "moms_quarterly:2026-Q4",
    ]

  async def test_does_not_query_fiscal_periods_when_the_caller_already_resolved_them(self, world: World, company: UUID) -> None:
    await world.generate(company, changed(self.NEW_COMPANY, fiscal_years=[]))
    assert world.reads_of("fiscal_periods") == 0
    await world.generate(company, self.NEW_COMPANY)
    assert world.reads_of("fiscal_periods") == 1

  async def test_carries_resolved_fiscal_years_through_to_deadline_settings(self) -> None:
    fiscal_years = [{"start": "2026-10-12", "end": "2027-12-31"}]
    assert to_deadline_settings({**SETTINGS, "fiscal_years": fiscal_years})["fiscal_years"] == fiscal_years


UNATTESTED = changed(
  SETTINGS, moms_period="quarterly", preliminary_tax_monthly=None, pays_salaries=False, employer_registered=None, fiscal_years=[]
)
"""An AB that set up its first employee but has not booked a salary run, so neither employer flag was ever attested (the
booked-run trigger never fired)."""


@pytest.mark.asyncio
class TestAgiRowsBeforeTheFirstSalaryRun:
  """crm#1790: AGI rows for an active salaried employee, generated on 9 November 2026."""

  @pytest.fixture(autouse=True)
  def on_9_november(self, clock: Clock) -> None:
    clock.at("2026-11-09T12:00:00Z")

  async def agi(self, world: World, company: UUID, settings: CompanySettingsForDeadlines = UNATTESTED) -> list[str]:
    rows = await world.generate(company, settings)
    return [f"{row['tax_period']}:{row['due_date']}" for row in rows if row["tax_deadline_type"] == "arbetsgivardeklaration"]

  async def test_creates_the_agi_rows_from_an_active_employee_with_a_monthly_salary(self, world: World, company: UUID) -> None:
    await world.employee(company)
    assert {"2026-10:2026-11-12", "2026-11:2026-12-14"} <= set(await self.agi(world, company))

  async def test_counts_an_hourly_employee_with_a_rate(self, world: World, company: UUID) -> None:
    await world.employee(company, monthly_salary=None, hourly_rate=200)
    assert "2026-11:2026-12-14" in await self.agi(world, company)

  async def test_creates_no_agi_row_from_an_employee_who_is_no_longer_active(self, world: World, company: UUID) -> None:
    await world.employee(company, is_active=False)
    assert await self.agi(world, company) == []

  async def test_creates_no_agi_row_from_an_active_employee_without_any_salary_set(self, world: World, company: UUID) -> None:
    await world.employee(company, monthly_salary=None)
    assert await self.agi(world, company) == []

  async def test_does_not_count_another_companys_employee(self, world: World, company: UUID) -> None:
    [other] = await world.companies(UNATTESTED)
    await world.employee(other)
    assert await self.agi(world, company) == []

  async def test_starts_at_the_first_employment_month_for_an_employee_who_has_not_started_yet(self, world: World, company: UUID) -> None:
    await world.employee(company, employment_start="2027-01-15")
    agi = await self.agi(world, company)
    assert agi and all(key >= "2027-01" for key in agi)
    assert "2027-01:2027-02-12" in agi

  async def test_keeps_an_explicit_not_a_registered_employer_and_never_reads_the_employees(self, world: World, company: UUID) -> None:
    await world.employee(company)
    assert await self.agi(world, company, changed(UNATTESTED, employer_registered=False)) == []
    assert world.reads_of("employees") == 0

  async def test_does_not_read_the_employees_when_a_flag_already_decides(self, world: World, company: UUID) -> None:
    assert "2026-11:2026-12-14" in await self.agi(world, company, changed(UNATTESTED, pays_salaries=True))
    assert world.reads_of("employees") == 0
    await self.agi(world, company)
    assert world.reads_of("employees") == 1

  async def test_carries_resolved_employee_evidence_through_to_deadline_settings(self) -> None:
    assert to_deadline_settings({**UNATTESTED, "salaried_employee_since": "2026-03-01"})["salaried_employee_since"] == "2026-03-01"

  async def test_the_nightly_backfill_adds_the_agi_rows_to_the_company_missing_them_once_and_leaves_the_rest_alone(
    self, world: World, db: Database, open_session: SessionOpener
  ) -> None:
    missing, regenerated, employee_left, not_an_employer = made = await world.companies(
      UNATTESTED, UNATTESTED, UNATTESTED, changed(UNATTESTED, employer_registered=False)
    )
    for company in made:
      await world.employee(company, is_active=company != employee_left)
    # What every company held before the fix: no AGI rows. The second already holds the rows the evidence expects.
    for company in (missing, employee_left, not_an_employer):
      await world.hold(company, stored_rows(company, changed(UNATTESTED, salaried_employee_since=None)))
    await world.hold(regenerated, stored_rows(regenerated, changed(UNATTESTED, salaried_employee_since="2026-03-01")))
    world.statements.clear()

    result = await backfill_missing_tax_deadlines(open_session)

    assert (result.companies_scanned, result.companies_repaired) == (4, 1)
    assert [call["company_id"] for call in world.replacements] == [str(missing)]
    assert "arbetsgivardeklaration:2026-11" in await db.deadlines(missing)
    # One read of the employees for every company, none per company.
    assert world.reads_of("employees") == 1


@pytest.mark.asyncio
class TestATimeBudget:
  """Three companies that all miss their AGI rows, as on the night a due date enters the horizon for everyone at once."""

  @pytest.fixture(autouse=True)
  def on_9_november(self, clock: Clock) -> None:
    clock.at("2026-11-09T12:00:00Z")

  async def three_to_repair(self, world: World) -> list[UUID]:
    companies = await world.companies(UNATTESTED, UNATTESTED, UNATTESTED)
    for company in companies:
      await world.employee(company)
      await world.hold(company, stored_rows(company, changed(UNATTESTED, salaried_employee_since=None)))
    return companies

  def first_repair_takes(self, world: World, ms: float) -> None:
    def spend() -> None:
      world.now_ms += ms
      world.after_replacement = None

    world.after_replacement = spend

  async def test_repairs_every_flagged_company_when_there_is_time(self, world: World, open_session: SessionOpener) -> None:
    await self.three_to_repair(world)
    result = await backfill_missing_tax_deadlines(open_session, deadline=world.now_ms + 60_000)
    assert (result.companies_repaired, result.companies_not_reached, len(world.replacements)) == (3, 0, 3)

  async def test_starts_no_repair_after_the_deadline_and_counts_the_companies_left_for_the_next_run(
    self, world: World, open_session: SessionOpener
  ) -> None:
    first, *left = await self.three_to_repair(world)
    self.first_repair_takes(world, 10_000)
    result = await backfill_missing_tax_deadlines(open_session, deadline=world.now_ms + 5_000)
    assert (result.companies_scanned, result.companies_repaired, result.companies_not_reached) == (3, 1, 2)
    assert [call["company_id"] for call in world.replacements] == [str(first)]
    # Nothing was written for the two left: they still miss their rows, which is what makes the next run find them.
    await backfill_missing_tax_deadlines(open_session)
    assert [call["company_id"] for call in world.replacements[1:]] == [str(company) for company in left]

  async def test_the_new_year_pass_stops_the_same_way(self, world: World, open_session: SessionOpener) -> None:
    await self.three_to_repair(world)
    self.first_repair_takes(world, 10_000)
    result = await generate_new_year_deadlines(open_session, deadline=world.now_ms + 5_000)
    assert (result.users_processed, result.companies_not_reached, len(world.replacements)) == (1, 2, 1)


DECEMBER = datetime(2026, 12, 20, 12, tzinfo=UTC)
JANUARY = datetime(2027, 1, 5, 12, tzinfo=UTC)
STILL_AHEAD = {"arbetsgivardeklaration:2026-12:2027-01-18", "moms_monthly:2026-11:2027-01-18", "moms_monthly:2026-12:2027-02-12"}


class TestAcrossTheNewYear:
  """crm#2128: a December or Q4 period falls due in the next calendar year, and the configs are keyed by the year of the
  period. Regenerated in January, the set must still hold them, or replace_system_tax_deadlines deletes the pending rows
  while they are still ahead."""

  def due_early_2027(self, settings: CompanySettingsForDeadlines, day: datetime) -> set[str]:
    """The expected rows made on `day` that fall due from 5 January through February 2027."""
    return {key for key in get_expected_upcoming_deadline_keys(settings, [], day) if "2027-01-05" <= key.rpartition(":")[2] <= "2027-02-28"}

  def test_the_rows_ahead_in_december_are_still_expected_in_january(self) -> None:
    quarterly = changed(SETTINGS, moms_period="quarterly")
    for settings in (SETTINGS, quarterly):
      assert self.due_early_2027(settings, JANUARY) == self.due_early_2027(settings, DECEMBER)
    assert self.due_early_2027(SETTINGS, JANUARY) >= STILL_AHEAD
    assert "moms_quarterly:2026-Q4:2027-02-12" in self.due_early_2027(quarterly, JANUARY)

  @pytest.mark.asyncio
  async def test_a_regeneration_in_january_keeps_them_in_the_set_it_replaces_with(self, world: World, company: UUID) -> None:
    world.clock.at("2027-01-05T12:00:00Z")
    assert {dated_key_of(row) for row in await world.generate(company, SETTINGS)} >= STILL_AHEAD

  @pytest.mark.asyncio
  async def test_the_new_year_pass_on_2_january_keeps_them_for_every_company(self, world: World, open_session: SessionOpener) -> None:
    world.clock.at("2027-01-01T23:30:00Z")
    await world.companies(SETTINGS)
    await generate_new_year_deadlines(open_session)
    [call] = world.replacements
    assert {dated_key_of(row) for row in call["rows"]} >= STILL_AHEAD

  def test_the_nightly_repair_leaves_a_company_holding_them_alone_in_january(self, clock: Clock) -> None:
    clock.at("2027-01-05T12:00:00Z")
    settings: list[Row] = [{**columns_of(SETTINGS), "company_id": "company-1", "fiscal_years": [], "tax_assessment_notices": []}]
    held = stored_rows("company-1", SETTINGS)
    assert set(map(dated_key_of, held)) >= STILL_AHEAD
    assert find_settings_missing_upcoming_deadlines(settings, held, [], JANUARY) == []
    assert find_settings_with_stale_upcoming_deadlines(settings, held, [], JANUARY) == []


class TestTheFirstForfallodagOfDebiteradPreliminarskatt:
  """A company approved for F-skatt during the year whose first debitering is due later: no F-skatt payment row for a
  month before the first förfallodag in Skatteverket's decision. Today is 27 November 2026; the first förfallodag is
  12 February 2027."""

  FIRST_DUE = changed(SETTINGS, preliminary_tax_first_due_date="2027-02-12", fiscal_years=[])
  YEARS = (2026, 2027)

  @pytest.fixture(autouse=True)
  def on_27_november(self, clock: Clock) -> None:
    clock.at("2026-11-27T12:00:00Z")

  def periods(self, rows: list[Row]) -> list[str]:
    return [row["tax_period"] for row in rows if row["tax_deadline_type"] == "f_skatt"]

  def test_is_a_tax_setting_saving_it_or_clearing_it_regenerates_the_deadlines(self) -> None:
    assert has_tax_relevant_fields({"preliminary_tax_first_due_date": "2027-02-12"})
    assert has_tax_relevant_fields({"preliminary_tax_first_due_date": None})

  def test_reaches_the_generator_from_a_stored_settings_row(self) -> None:
    def first_due(settings: Mapping[str, Any]) -> str | None:
      return to_deadline_settings(settings)["preliminary_tax_first_due_date"]

    assert first_due(self.FIRST_DUE) == "2027-02-12"
    assert "preliminary_tax_first_due_date" not in SETTINGS and first_due(SETTINGS) is None

  @pytest.mark.asyncio
  async def test_generates_f_skatt_rows_from_that_month_on_and_leaves_every_other_deadline_as_it_was(self, world: World, company: UUID) -> None:
    rows = await world.generate(company, self.FIRST_DUE, self.YEARS)
    assert self.periods(rows)[0] == min(self.periods(rows)) == "2027-02"
    before = await world.generate(company, changed(SETTINGS, fiscal_years=[]), self.YEARS)
    assert {"2026-12", "2027-01", "2027-02"} <= set(self.periods(before))
    # Only F-skatt rows differ.
    others = [[key_of(row) for row in made if row["tax_deadline_type"] != "f_skatt"] for made in (rows, before)]
    assert others[0] == others[1]

  def test_the_nightly_repair_agrees_an_open_row_before_that_month_is_stale_the_regenerated_set_is_not(self) -> None:
    today = datetime(2026, 11, 27, 12, tzinfo=UTC)
    settings: list[Row] = [{**self.FIRST_DUE, "company_id": "company-1"}]
    regenerated = rows_for("company-1", get_expected_upcoming_deadline_keys(self.FIRST_DUE, self.YEARS, today))
    december = rows_for("company-1", ["f_skatt:2026-12:2026-12-14"])
    completed = rows_for("company-1", ["f_skatt:2026-12:2026-12-14"], is_completed=True)
    assert min(self.periods(regenerated)) == "2027-02"
    assert find_settings_missing_upcoming_deadlines(settings, regenerated, self.YEARS, today) == []
    assert find_settings_with_stale_upcoming_deadlines(settings, regenerated, self.YEARS, today) == []
    assert find_settings_with_stale_upcoming_deadlines(settings, regenerated + december, self.YEARS, today) == settings
    # A completed December row is history: never stale, never replaced.
    assert find_settings_with_stale_upcoming_deadlines(settings, regenerated + completed, self.YEARS, today) == []
