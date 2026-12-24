"""src/lib/vat/__tests__/period-selection.test.ts and period-selection-filed.test.ts. A date is midnight UTC, the same Swedish
calendar day as the TS cases' local-time one."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import pytest
from api.common import dates
from api.reports import service as reports
from api.reports.period_dates import fiscal_period_for_vat_year
from api.tests.vat.conftest import Filer
from api.vat.period_defaults import VatPeriodType
from api.vat.period_selection import resolve_initial_vat_period_selection

AUG_27 = datetime(2026, 8, 27)
SEP_17 = datetime(2026, 9, 17)


def seed(moms_period: VatPeriodType | None, today: datetime, *, over_40m: bool = False, **options: Any) -> tuple[str, int, int]:
  selected = resolve_initial_vat_period_selection(moms_period=moms_period, over_40m=over_40m, today=today, **options)
  return selected["period_type"], selected["year"], selected["period"]


def filed(*keys: tuple[str, int, int]) -> Callable[[VatPeriodType, int, int], bool]:
  return lambda period_type, year, period: (period_type, year, period) in keys


class TestResolveInitialVatPeriodSelection:
  def test_seeds_a_yearly_setting_with_the_most_recently_ended_rakenskapsar(self) -> None:
    # Calendar räkenskapsår: 2025 is the one that has ended and can be filed.
    assert seed("yearly", AUG_27) == ("yearly", 2025, 1)
    # Räkenskapsår ending in June: the one ending 2026-06-30 has ended.
    assert seed("yearly", AUG_27, fiscal_year_end_month=6) == ("yearly", 2026, 1)

  def test_seeds_the_most_recently_ended_quarter_for_a_quarterly_setting(self) -> None:
    assert seed("quarterly", AUG_27) == ("quarterly", 2026, 2)

  def test_rolls_a_quarterly_seed_back_across_the_year_boundary_in_q1(self) -> None:
    assert seed("quarterly", datetime(2026, 2, 10)) == ("quarterly", 2025, 4)

  def test_seeds_monthly_filers_from_the_deadline_aware_default(self) -> None:
    # June's declaration is due 17 Aug, so June is the open one.
    assert seed("monthly", datetime(2026, 8, 6)) == ("monthly", 2026, 6)

  def test_honors_the_over_40m_monthly_rule(self) -> None:
    assert seed("monthly", datetime(2026, 8, 6), over_40m=True) == ("monthly", 2026, 7)

  def test_falls_back_to_quarterly_when_moms_period_is_unset(self) -> None:
    assert seed(None, AUG_27) == ("quarterly", 2026, 2)


class TestWithFiledPeriods:
  """Issues #2746, #2786: a filed period must not reopen on every visit. The seed steps past filed periods up to (never past)
  the period running today, for every cadence, helårsmoms included."""

  def test_opens_the_next_quarter_once_the_most_recently_ended_one_is_filed(self) -> None:
    # Q2 ended and was filed in August; Q3 is running.
    assert seed("quarterly", SEP_17, is_filed=filed(("quarterly", 2026, 2))) == ("quarterly", 2026, 3)

  def test_stays_on_the_ended_quarter_while_it_is_not_filed(self) -> None:
    assert seed("quarterly", SEP_17, is_filed=filed(("quarterly", 2026, 1))) == ("quarterly", 2026, 2)

  def test_never_steps_past_the_running_period_whatever_the_predicate_says(self) -> None:
    assert seed("quarterly", SEP_17, is_filed=lambda *_: True) == ("quarterly", 2026, 3)

  def test_rolls_into_the_new_year_when_q4_was_filed_in_january(self) -> None:
    assert seed("quarterly", datetime(2026, 1, 20), is_filed=filed(("quarterly", 2025, 4))) == ("quarterly", 2026, 1)

  def test_steps_a_monthly_filer_from_a_filed_m_minus_2_to_m_minus_1_only(self) -> None:
    # June is the default (due 17 Aug). June filed, July not.
    assert seed("monthly", datetime(2026, 8, 6), is_filed=filed(("monthly", 2026, 6))) == ("monthly", 2026, 7)

  def test_steps_past_two_filed_months_up_to_the_running_month(self) -> None:
    assert seed("monthly", datetime(2026, 8, 6), is_filed=filed(("monthly", 2026, 6), ("monthly", 2026, 7))) == ("monthly", 2026, 8)

  def test_opens_the_running_rakenskapsar_once_the_last_one_is_filed(self) -> None:
    assert seed("yearly", SEP_17, fiscal_year_end_month=12, is_filed=filed(("yearly", 2025, 1))) == ("yearly", 2026, 1)

  def test_stays_on_the_ended_rakenskapsar_while_it_is_not_filed(self) -> None:
    assert seed("yearly", SEP_17, fiscal_year_end_month=12, is_filed=filed(("yearly", 2024, 1))) == ("yearly", 2025, 1)

  def test_names_a_broken_rakenskapsar_by_the_year_it_ends_and_steps_past_it_once_filed(self) -> None:
    # Räkenskapsår July-June: the year ending 2026-06-30 has ended (key 2026) and the one ending 2027-06-30 is running.
    assert seed("yearly", SEP_17, fiscal_year_end_month=6) == ("yearly", 2026, 1)
    assert seed("yearly", SEP_17, fiscal_year_end_month=6, is_filed=filed(("yearly", 2026, 1))) == ("yearly", 2027, 1)
    # On the räkenskapsår's last day it is still running.
    assert seed("yearly", datetime(2026, 6, 30), fiscal_year_end_month=6) == ("yearly", 2025, 1)

  def test_never_steps_a_yearly_filer_past_the_running_rakenskapsar(self) -> None:
    assert seed("yearly", SEP_17, fiscal_year_end_month=12, is_filed=lambda *_: True) == ("yearly", 2026, 1)

  def test_behaves_as_before_when_no_predicate_is_given(self) -> None:
    assert seed("quarterly", SEP_17) == ("quarterly", 2026, 2)


PERIODS = [
  {"id": "fy-2025", "period_start": "2024-07-01", "period_end": "2025-06-30"},
  {"id": "fy-2026", "period_start": "2025-07-01", "period_end": "2026-06-30"},
  {"id": "fy-2027", "period_start": "2026-07-01", "period_end": "2027-06-30"},
]


def picked(periods: list[dict[str, str]], year: int, today: str) -> str | None:
  period = fiscal_period_for_vat_year(periods, year, today)
  return period["id"] if period is not None else None


@pytest.fixture
def on_day(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.setSystemTime for the Swedish-day readers of api.common.dates."""

  def set_day(day: str) -> None:
    class Frozen(datetime):
      @classmethod
      def now(cls, tz: Any = None) -> datetime:
        return datetime.combine(date.fromisoformat(day), datetime.min.time(), UTC).replace(hour=10)

    monkeypatch.setattr(dates, "datetime", Frozen)

  return set_day


@pytest.mark.needs_stub("api.reports.period_dates.fiscal_period_for_vat_year")
class TestFiscalPeriodForVatYear:
  def test_finds_the_rakenskapsar_that_ends_in_the_key_year(self) -> None:
    assert picked(PERIODS, 2026, "2026-09-17") == "fy-2026"
    assert picked(PERIODS, 2027, "2026-09-17") == "fy-2027"

  def test_skips_a_rakenskapsar_that_has_not_started_and_answers_none_when_none_matches(self) -> None:
    assert picked(PERIODS, 2027, "2026-06-30") is None
    assert picked(PERIODS, 2030, "2026-09-17") is None

  def test_takes_the_later_one_when_an_omlaggning_ends_two_in_the_same_year(self) -> None:
    changed = [
      {"id": "broken", "period_start": "2025-05-01", "period_end": "2026-04-30"},
      {"id": "short", "period_start": "2026-05-01", "period_end": "2026-12-31"},
    ]
    assert picked(changed, 2026, "2027-01-10") == "short"

  @pytest.mark.asyncio
  async def test_is_the_year_the_declaration_reads_when_an_omlaggning_ends_two_in_one_calendar_year(self, filer: Filer, on_day: Callable[[str], None]) -> None:
    spans = [("2026-01-01", "2026-06-30"), ("2026-07-01", "2026-12-31")]
    await filer.years(*spans)
    changed = [{"period_start": start, "period_end": end} for start, end in spans]
    for today, expected in (("2026-03-01", spans[0]), ("2026-09-01", spans[1]), ("2027-02-01", spans[1])):
      on_day(today)
      declared = await reports.resolve_period_dates(filer.session, filer.company_id, "yearly", 2026, 1)
      year = fiscal_period_for_vat_year(changed, 2026, today)
      assert year is not None
      assert (declared["start"], declared["end"]) == (year["period_start"], year["period_end"]) == expected

  @pytest.mark.asyncio
  async def test_names_a_year_not_started_when_the_declaration_asks_for_it_but_the_picker_does_not_list_it(
    self, filer: Filer, on_day: Callable[[str], None]
  ) -> None:
    await filer.years(("2026-07-01", "2027-06-30"))
    on_day("2026-03-01")
    declared = await reports.resolve_period_dates(filer.session, filer.company_id, "yearly", 2027, 1)
    assert declared == {"start": "2026-07-01", "end": "2027-06-30", "source": "fiscal_period"}
    assert picked([{"id": "next", "period_start": "2026-07-01", "period_end": "2027-06-30"}], 2027, "2026-03-01") is None
