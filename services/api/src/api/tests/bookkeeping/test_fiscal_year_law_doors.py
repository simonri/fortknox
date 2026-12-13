"""Port of src/lib/bookkeeping/__tests__/fiscal-year-law-doors.test.ts (28 cases, 33 runs).

The räkenskapsår rules hold the same at every door: a year has ended only when its last day has passed in Sweden, a
räkenskapsår is at most 18 months counted one way, an enskild firma keeps the calendar year, and a year after a gap
is not a first year. The doors are real Postgres rows; the TS's Date faking is today moved in api.common.dates.

Owners: the year-end, period and fiscal-year services are bookkeeping's ports at the previous pin (year-end-service.ts
and period-service.ts in bookkeeping.delta.28, fiscal-year-service.ts in bookkeeping.delta.26): the cases they do not
yet answer as at f55bc8614 are strict xfails behind those rows. The iXBRL preflight (closing.api.08, with
closing.api.06's makeInput), the VAT filing record (vat.api.01), the imported years to klarmarkera (onboarding.api.02)
and the SIE precheck (import_export.api.10) are not ported: their cases are needs_stub, and a TS case that walks a
ported door and an unported one is split in two. The year picker (resolveInitialFiscalScope) is web:
apps/web/src/lib/reference-data/fiscal-scope-law-doors.test.ts.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping import period_service
from api.bookkeeping.fiscal_year_service import OperationContext, create_fiscal_period, update_fiscal_period
from api.bookkeeping.period_service import assert_period_externally_closable
from api.bookkeeping.year_end_service import validate_year_end_readiness
from api.common import dates
from api.companies.company_helpers import compute_fiscal_period
from api.teams.kpi import FiscalPeriodLite, pick_current_period
from api.tests.bookkeeping.test_year_end_service import insert_year
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

YEAR_END_HEAD = behind_pin("files", "src/lib/core/bookkeeping/year-end-service.ts", "the year-end law doors (calendar year, overlap, Swedish day)")
PERIOD_HEAD = behind_pin("files", "src/lib/core/bookkeeping/period-service.ts", "klarmarkera only after the last day has passed")
FISCAL_YEAR_HEAD = behind_pin("files", "src/lib/core/bookkeeping/fiscal-year-service.ts", "the enskild firma calendar year and first-year doors")

PREFLIGHT = "api.closing.service.run_preflight_checks"
VAT_FILING = "api.vat.filing_record.vat_filing_date_problem"
CLOSABLE_YEARS = "api.onboarding.service.closable_imported_years"
SIE_PRECHECK = "api.sie.service.precheck_fiscal_period"

LAST_DAY = "2026-12-31"
DAY_AFTER = "2027-01-01"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  install_year_end_fakes(monkeypatch)


@pytest.fixture
def on_day(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
  """vi.setSystemTime(`${day}T10:00:00Z`): the clock api.common.dates reads."""

  def set_day(day: str) -> None:
    instant = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    class _Fixed(datetime):
      @classmethod
      def now(cls, tz: Any = None) -> Any:  # type: ignore[override]
        return instant.astimezone(tz) if tz is not None else instant.astimezone(UTC).replace(tzinfo=None)

    monkeypatch.setattr(dates, "datetime", _Fixed)

  yield set_day


@dataclass
class Books:
  session: AsyncSession
  company_id: UUID
  user_id: UUID
  ids: dict[str, UUID]

  def ctx(self) -> OperationContext:
    return OperationContext(session=self.session, company_id=self.company_id, user_id=self.user_id, log=structlog.get_logger("test"))

  def name_of(self, period_id: Any) -> str | None:
    return next((name for name, id_ in self.ids.items() if str(id_) == str(period_id)), None)


async def company(session: AsyncSession, entity_type: str, periods: list[tuple[str, str, str]], *, settings_entity_type: str | None | bool = True) -> Books:
  """A company of the form with the named years, and its settings row (the form again, unless overridden).

  The years are stored before the company takes its form: enforce_fiscal_year_law refuses a broken year for an
  enskild firma on insert, and these are the years already stored (before the rule, or before a change of form) that
  the doors must still read."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type="aktiebolag")
  await insert_company_member(session, company_id, user_id, "owner")
  ids = {name: await insert_year(session, company_id, user_id, start, end) for name, start, end in periods}
  await session.execute(text("UPDATE companies SET entity_type = :e WHERE id = :c"), {"e": entity_type, "c": company_id})
  form = entity_type if settings_entity_type is True else settings_entity_type
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, entity_type, accounting_method) VALUES (:c, :u, :e, 'accrual')"),
    {"c": company_id, "u": user_id, "e": form},
  )
  return Books(session, company_id, user_id, ids)


async def readiness(books: Books, name: str) -> dict[str, Any]:
  return await validate_year_end_readiness(books.session, books.company_id, books.user_id, str(books.ids[name]))


def blocker_codes(result: dict[str, Any]) -> list[str]:
  return [b["code"] for b in result["blockers"]]


def fy2026() -> tuple[str, str, str]:
  return ("fy2026", "2026-01-01", LAST_DAY)


class TestAYearHasEndedOnlyWhenItsLastDayHasPassedInSweden:
  @pytest.mark.parametrize(("day", "refused"), [pytest.param(LAST_DAY, True, marks=YEAR_END_HEAD), (DAY_AFTER, False)])
  async def test_year_end_readiness_on(self, session: AsyncSession, on_day: Any, day: str, refused: bool) -> None:
    on_day(day)
    result = await readiness(await company(session, "aktiebolag", [fy2026()]), "fy2026")
    assert ("PERIOD_NOT_ENDED" in blocker_codes(result)) is refused

  @pytest.mark.parametrize(("day", "code"), [pytest.param(LAST_DAY, "FISCAL_PERIOD_CLOSE_EXTERNAL_NOT_ENDED", marks=PERIOD_HEAD), (DAY_AFTER, None)])
  async def test_klarmarkera_on(self, session: AsyncSession, on_day: Any, day: str, code: str | None) -> None:
    on_day(day)
    books = await company(session, "aktiebolag", [fy2026()])
    period = await period_service.fetch_period(session, books.company_id, books.ids["fy2026"])
    assert period is not None
    try:
      await assert_period_externally_closable(session, books.company_id, period)
      refusal = None
    except Exception as error:  # noqa: BLE001: the TS read the code off whatever the promise rejected with
      refusal = getattr(error, "code", None)
    assert refusal == code

  @pytest.mark.needs_stub(PREFLIGHT)
  async def test_reads_the_same_at_the_ixbrl_preflight(self) -> None:
    from api.closing.service import run_preflight_checks
    from api.tests.closing.ixbrl_fixtures import make_input  # type: ignore[import-not-found]

    input_ = make_input()
    input_["period"]["end"] = LAST_DAY
    assert "1015" in [i["code"] for i in run_preflight_checks(input_, LAST_DAY)["issues"]]
    assert "1015" not in [i["code"] for i in run_preflight_checks(input_, DAY_AFTER)["issues"]]

  @pytest.mark.needs_stub(VAT_FILING)
  async def test_reads_the_same_on_a_vat_filing(self) -> None:
    from api.vat.filing_record import vat_filing_date_problem

    filing = {"periodType": "yearly", "year": 2026, "period": 1, "filedOn": LAST_DAY}
    assert vat_filing_date_problem(filing, LAST_DAY, 12) == "VAT_FILING_PERIOD_NOT_ENDED"
    assert vat_filing_date_problem({**filing, "filedOn": DAY_AFTER}, DAY_AFTER, 12) is None

  @pytest.mark.needs_stub(CLOSABLE_YEARS)
  async def test_reads_the_same_among_the_imported_years_to_klarmarkera(self) -> None:
    from api.onboarding.service import closable_imported_years

    def row(id_: str, start: str, end: str) -> dict[str, Any]:
      return {
        "id": id_,
        "company_id": "company-1",
        "name": id_,
        "period_start": start,
        "period_end": end,
        "is_closed": False,
        "locked_at": None,
        "closed_externally": False,
        "closing_entry_id": None,
        "opening_balances_set": False,
        "previous_period_id": None,
      }

    years = [row(*fy2026()), row("fy2027", "2027-01-01", "2027-12-31")]
    assert closable_imported_years(years, LAST_DAY) == []
    assert len(closable_imported_years(years, DAY_AFTER)) == 1

  async def test_reads_the_same_in_the_byra_figures_where_a_year_ending_today_is_the_one_running(self) -> None:
    lite = [
      FiscalPeriodLite(id="a", company_id="company-1", period_start="2025-01-01", period_end="2025-12-31"),
      FiscalPeriodLite(id="b", company_id="company-1", period_start="2027-01-01", period_end="2027-12-31"),
    ]
    today = pick_current_period(lite, "2025-12-31")
    assert today is not None
    assert today.id == "a"
    later = pick_current_period(lite, "2026-06-01")
    assert later is not None
    assert later.id == "a"


class TestARakenskapsarIsAtMost18MonthsCountedOneWay:
  @pytest.mark.needs_stub(PREFLIGHT)
  @pytest.mark.parametrize(
    ("start", "end", "over"),
    [("2024-01-31", "2025-07-31", True), ("2024-03-31", "2025-09-30", True), ("2024-03-01", "2025-08-31", False), ("2024-03-15", "2025-08-31", False)],
  )
  async def test_on_the_ixbrl_preflight(self, start: str, end: str, over: bool) -> None:
    from api.closing.service import run_preflight_checks
    from api.tests.closing.ixbrl_fixtures import make_input  # type: ignore[import-not-found]

    input_ = make_input()
    input_["period"] = {"start": start, "end": end}
    assert any(issue["code"] == "1046" for issue in run_preflight_checks(input_, "2026-11-01")["issues"]) is over


def year_input(start: str, end: str) -> dict[str, Any]:
  return {"name": "x", "period_start": start, "period_end": end}


def existing() -> list[tuple[str, str, str]]:
  return [fy2026()]


async def sie_precheck(books: Books, start: str, end: str) -> dict[str, Any]:
  from api.sie.service import precheck_fiscal_period

  verdict = await precheck_fiscal_period(books.session, books.company_id, start, end)
  return dict(verdict)


class TestAnEnskildFirmaKeepsTheCalendarYearOnEveryDoor:
  @FISCAL_YEAR_HEAD
  async def test_refuses_a_new_year_ending_anywhere_but_31_december(self, session: AsyncSession) -> None:
    books = await company(session, "enskild_firma", existing())
    outcome = await create_fiscal_period(books.ctx(), year_input("2027-01-01", "2027-06-30"), dry_run=True)
    assert (outcome.ok, outcome.code, outcome.details["rule"]) == (False, "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR", "end_31_december")

  @FISCAL_YEAR_HEAD
  async def test_refuses_a_later_year_starting_after_1_january(self, session: AsyncSession) -> None:
    books = await company(session, "enskild_firma", [("fy2026", "2026-01-01", "2026-06-30")])
    outcome = await create_fiscal_period(books.ctx(), year_input("2026-07-01", "2026-12-31"), dry_run=True)
    assert (outcome.ok, outcome.code, outcome.details["rule"]) == (False, "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR", "start_1_january")

  async def test_takes_a_first_year_from_any_day_to_31_december_up_to_18_months(self, session: AsyncSession) -> None:
    books = await company(session, "enskild_firma", [])
    outcome = await create_fiscal_period(books.ctx(), year_input("2025-07-14", "2026-12-31"), dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)

  async def test_leaves_an_aktiebolag_its_broken_year(self, session: AsyncSession) -> None:
    books = await company(session, "aktiebolag", [])
    outcome = await create_fiscal_period(books.ctx(), year_input("2026-07-01", "2027-06-30"), dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)

  @pytest.mark.needs_stub(SIE_PRECHECK)
  async def test_refuses_the_same_year_through_the_sie_door_before_anything_is_written(self, session: AsyncSession) -> None:
    verdict = await sie_precheck(await company(session, "enskild_firma", existing()), "2027-01-01", "2027-06-30")
    assert verdict["verdict"] == "invalid"
    assert "31 december" in verdict["message"]

  @pytest.mark.needs_stub(SIE_PRECHECK)
  async def test_refuses_a_broken_year_file_for_a_new_company_too(self, session: AsyncSession) -> None:
    verdict = await sie_precheck(await company(session, "enskild_firma", []), "2021-09-01", "2022-08-31")
    assert verdict["verdict"] == "invalid"

  @pytest.mark.needs_stub(SIE_PRECHECK)
  async def test_does_not_count_the_empty_seed_the_import_deletes_as_a_year_before_the_file(self, session: AsyncSession) -> None:
    books = await company(session, "enskild_firma", [("seed", "2025-01-01", "2025-12-31")])
    verdict = await sie_precheck(books, "2025-07-01", "2026-12-31")
    assert verdict["verdict"] == "create"
    assert books.name_of(verdict["replacesEmptyPeriodId"]) == "seed"

  @pytest.mark.needs_stub(SIE_PRECHECK)
  async def test_still_counts_a_year_the_import_keeps(self, session: AsyncSession) -> None:
    books = await company(session, "enskild_firma", [("kept", "2023-01-01", "2023-12-31"), ("seed", "2025-01-01", "2025-12-31")])
    verdict = await sie_precheck(books, "2025-07-01", "2026-12-31")
    assert verdict["verdict"] == "invalid"

  @pytest.mark.needs_stub(SIE_PRECHECK)
  async def test_leaves_the_sie_door_open_for_an_aktiebolag_on_the_same_dates(self, session: AsyncSession) -> None:
    verdict = await sie_precheck(await company(session, "aktiebolag", []), "2021-09-01", "2022-08-31")
    assert verdict["verdict"] == "create"

  @YEAR_END_HEAD
  async def test_stops_a_year_end_before_the_closing_entry_when_the_next_year_would_be_refused(self, session: AsyncSession, on_day: Any) -> None:
    on_day("2027-10-01")
    result = await readiness(await company(session, "enskild_firma", [("fy", "2026-09-01", "2027-08-31")]), "fy")
    assert "NEXT_PERIOD_NOT_CALENDAR_YEAR" in blocker_codes(result)

  async def test_lets_a_calendar_year_through_and_an_aktiebolag_on_the_same_dates(self, session: AsyncSession, on_day: Any) -> None:
    on_day("2027-10-01")
    calendar = await readiness(await company(session, "enskild_firma", [("fy", "2026-01-01", "2026-12-31")]), "fy")
    assert "NEXT_PERIOD_NOT_CALENDAR_YEAR" not in blocker_codes(calendar)
    aktiebolag = await readiness(await company(session, "aktiebolag", [("fy", "2026-09-01", "2027-08-31")]), "fy")
    assert "NEXT_PERIOD_NOT_CALENDAR_YEAR" not in blocker_codes(aktiebolag)

  @YEAR_END_HEAD
  async def test_reads_the_form_off_the_company_when_the_settings_row_has_none(self, session: AsyncSession, on_day: Any) -> None:
    on_day("2027-10-01")
    books = await company(session, "enskild_firma", [("fy", "2026-09-01", "2027-08-31")], settings_entity_type=None)
    assert "NEXT_PERIOD_NOT_CALENDAR_YEAR" in blocker_codes(await readiness(books, "fy"))

  @YEAR_END_HEAD
  async def test_stops_a_year_end_before_the_closing_entry_when_a_later_year_sits_inside_the_next_twelve_months(
    self, session: AsyncSession, on_day: Any
  ) -> None:
    on_day("2025-10-01")
    books = await company(session, "aktiebolag", [("fy", "2024-01-01", "2024-12-31"), ("later", "2025-07-01", "2026-06-30")])
    blocker = next((b for b in (await readiness(books, "fy"))["blockers"] if b["code"] == "NEXT_PERIOD_OVERLAPS"), None)
    assert blocker is not None
    assert "2025-07-01" in blocker["message"]

  async def test_lets_a_year_end_through_when_twelve_months_fit_before_a_later_year(self, session: AsyncSession, on_day: Any) -> None:
    on_day("2027-10-01")
    books = await company(session, "aktiebolag", [("fy", "2024-01-01", "2024-12-31"), ("later", "2026-01-01", "2026-12-31")])
    assert "NEXT_PERIOD_OVERLAPS" not in blocker_codes(await readiness(books, "fy"))

  @pytest.mark.needs_stub(SIE_PRECHECK)
  async def test_with_broken_years_already_stored_still_reads_its_own_years_through_the_sie_door(self, session: AsyncSession) -> None:
    books = await company(session, "enskild_firma", [("fy", "2024-09-01", "2025-08-31")])
    verdict = await sie_precheck(books, "2024-09-01", "2025-08-31")
    assert verdict == {"verdict": "match", "periodId": str(books.ids["fy"])}

  async def test_with_broken_years_already_stored_still_renames_one(self, session: AsyncSession) -> None:
    books = await company(session, "enskild_firma", [("fy", "2024-09-01", "2025-08-31")])
    outcome = await update_fiscal_period(books.ctx(), str(books.ids["fy"]), {"name": "Nytt namn"}, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)

  async def test_keeps_refusing_a_re_date_in_the_same_words(self, session: AsyncSession) -> None:
    books = await company(session, "enskild_firma", existing())
    outcome = await update_fiscal_period(books.ctx(), str(books.ids["fy2026"]), {"period_end": "2026-06-30"}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR")

  async def test_refuses_a_first_year_not_ending_31_december_at_onboarding(self) -> None:
    computed = compute_fiscal_period(
      {"entity_type": "enskild_firma", "is_first_fiscal_year": True, "first_year_start": "2026-03-10", "first_year_end": "2026-06-30"}
    )
    assert computed.error is not None
    assert "31 December" in computed.error


# Each TS case walks the create door (fiscal-year-service.ts) and then the SIE door (import_export.api.10): split, so
# the create half runs while the SIE half waits for its owner.
class TestAYearAfterAGapIsNotAFirstYear:
  async def test_still_may_not_start_mid_month_on_the_create_door(self, session: AsyncSession) -> None:
    books = await company(session, "aktiebolag", [("fy2023", "2023-01-01", "2023-12-31")])
    created = await create_fiscal_period(books.ctx(), year_input("2025-03-14", "2025-12-31"), dry_run=True)
    assert (created.ok, created.code) == (False, "FISCAL_PERIOD_START_NOT_FIRST_OF_MONTH")

  @pytest.mark.needs_stub(SIE_PRECHECK)
  async def test_still_may_not_start_mid_month_on_the_sie_door(self, session: AsyncSession) -> None:
    books = await company(session, "aktiebolag", [("fy2023", "2023-01-01", "2023-12-31")])
    assert (await sie_precheck(books, "2025-03-14", "2025-12-31"))["verdict"] == "invalid"

  async def test_starts_mid_month_on_the_create_door_when_no_year_starts_before_it_whatever_comes_later(self, session: AsyncSession) -> None:
    books = await company(session, "aktiebolag", [("fy2025", "2025-01-01", "2025-12-31")])
    created = await create_fiscal_period(books.ctx(), year_input("2024-03-14", "2024-12-31"), dry_run=True)
    assert (created.ok, created.dry_run) == (True, True)

  @pytest.mark.needs_stub(SIE_PRECHECK)
  async def test_starts_mid_month_on_the_sie_door_when_no_year_starts_before_it_whatever_comes_later(self, session: AsyncSession) -> None:
    books = await company(session, "aktiebolag", [("fy2025", "2025-01-01", "2025-12-31")])
    assert (await sie_precheck(books, "2024-03-14", "2024-12-31"))["verdict"] == "create"
