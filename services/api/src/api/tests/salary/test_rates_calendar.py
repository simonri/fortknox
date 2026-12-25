"""Port of src/lib/salary/__tests__/rates-calendar.test.ts (5 cases) at f55bc8614: the calendar tripwire for the yearly figures that
live in code. Fails CI once a due date (api.salary.rates_calendar) has passed without next year's figures, so a
missing year is found in December, not by a January payroll. The referensränta is set per calendar half-year (Räntelagen
9 §), so its row is required once the half-year has begun.

When this fails: add next year's figures from their official sources, never by copying last year's.
"""

from datetime import UTC, datetime

import pytest
from api.bookkeeping.mapping_engine import CAPITALIZATION_THRESHOLD_YEARS
from api.common.dates import today_iso_stockholm
from api.invoices.late_payment_interest import has_referensranta_for
from api.salary.rates_calendar import PAYROLL_RATES_DUE, TAX_TABLE_FALLBACK_DUE, DueDay, is_due, required_years
from api.salary.tax_tables_fallback import FALLBACK_TAX_TABLE_YEARS


def _utc(iso: str) -> datetime:
  return datetime.fromisoformat(iso.replace("Z", "+00:00"))


class TestRatesCalendar:
  def test_asks_for_next_year_only_once_the_swedish_due_date_has_passed(self) -> None:
    due = DueDay(month=12, day=10)
    assert required_years(due, _utc("2026-12-09T22:59:59Z")) == [2026]
    assert required_years(due, _utc("2026-12-09T23:00:00Z")) == [2026, 2027]
    assert required_years(due, _utc("2027-01-02T08:00:00Z")) == [2027]
    assert is_due(due, _utc("2026-06-01T00:00:00Z")) is False

  def test_keeps_every_due_date_before_the_year_turns(self) -> None:
    for due in (PAYROLL_RATES_DUE, TAX_TABLE_FALLBACK_DUE):
      assert is_due(due, _utc("2026-12-31T00:00:00Z")) is True


class TestYearlyFiguresInCode:
  def test_has_the_half_prisbasbelopp_capitalization_threshold_for_every_required_year(self) -> None:
    for year in required_years(PAYROLL_RATES_DUE, datetime.now(UTC)):
      assert year in CAPITALIZATION_THRESHOLD_YEARS, f"api/bookkeeping/mapping_engine.py PRISBASBELOPP_HALVES has no {year}"

  @pytest.mark.needs_stub("api.invoices.late_payment_interest.has_referensranta_for")
  def test_has_the_referensranta_for_the_half_year_that_has_begun(self) -> None:
    today = today_iso_stockholm()
    assert has_referensranta_for(today), (
      f"api/invoices/late_payment_interest.py REFERENSRANTA_HISTORY has no row for the half-year of {today}: add Riksbanken's rate from riksbank.se"
    )

  def test_bundles_the_fallback_tax_tables_for_every_required_year(self) -> None:
    for year in required_years(TAX_TABLE_FALLBACK_DUE, datetime.now(UTC)):
      assert year in FALLBACK_TAX_TABLE_YEARS, (
        f"api/salary/tax_tables_fallback.py has no {year}: regenerate it with the import-tax-tables script (salary.script.01) --year {year}"
      )
