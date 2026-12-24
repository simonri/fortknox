"""Golden parity of the salary calculation salary.api.01 ported early for the calculate route: the bundled tax
tables and their lookup, the engine, the absence derivation and the leave calculators (recorded by
docs/port/tools/parity/record_salary_calculation.py; the table there maps each fixture to its TS and Python).

The recorded args arrive as Decimal; the ports compute on the TS's doubles, so the args are handed over as floats
and every float result is compared as the Decimal of its shortest digits (a one-ulp drift still fails). A throw the
oracle caught is `{error: message}`, so the message is compared too.
"""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from api.money import from_double, to_double
from api.salary import calculation_engine, calendar_leave, derive_absence_line_items, tax_tables
from api.salary.tax_tables_fallback import FALLBACK_TAX_TABLES
from api.tax import service as tax_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.parity.conftest import ParityFixture
from api.tests.salary.owner_fakes import is_swedish_holiday_iso

_CAMEL_TO_SNAKE = {
  "monthlySalary": "monthly_salary",
  "payrollConfig": "payroll_config",
  "periodDays": "period_days",
  "lookbackSickDates": "lookback_sick_dates",
  "lookbackSickDays": "lookback_sick_days",
  "vabDaysYtd": "vab_days_ytd",
  "parentalDaysPregnancyYtd": "parental_days_pregnancy_ytd",
  "hoursPerDay": "hours_per_day",
  "karensPeriodsAdjustment": "karens_periods_adjustment",
  "dailyDivisor": "daily_divisor",
  "hoursPerWeek": "hours_per_week",
  "workdaysPerWeek": "workdays_per_week",
  "calculationPolicy": "calculation_policy",
  "periodStart": "period_start",
  "periodEnd": "period_end",
  "contextDays": "context_days",
  "days": "days",
  "calendarFromStart": "calendar_from_start",
  "salaryType": "salary_type",
  "hourlyRate": "hourly_rate",
}


@pytest.fixture(autouse=True)
def _holidays(monkeypatch: pytest.MonkeyPatch) -> None:
  """tax's holiday calendar (stub) says whether a gap between two sick rows held a working day."""
  fake_if_stubbed(monkeypatch, tax_service, "is_swedish_holiday_iso", is_swedish_holiday_iso)


def _is_undefined(value: Any) -> bool:
  return type(value).__name__ == "_Undefined"


def _floats(value: Any) -> Any:
  """Recorded args as the port takes them: Decimal numbers as the doubles the TS held, undefined keys dropped."""
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, dict):
    return {k: _floats(v) for k, v in value.items() if not _is_undefined(v)}
  if isinstance(value, list):
    return [_floats(v) for v in value]
  return None if _is_undefined(value) else value


def _decimals(value: Any) -> Any:
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, dict):
    return {k: _decimals(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [_decimals(v) for v in value]
  return value


def _snake(options: dict[str, Any]) -> dict[str, Any]:
  return {_CAMEL_TO_SNAKE[k]: v for k, v in options.items()}


def _guarded(fn: Callable[[], Any]) -> Any:
  try:
    return _decimals(fn())
  except (ValueError, tax_tables.TaxTableUnavailableError) as err:
    return {"error": str(err)}


def test_fallback_tables_are_the_ts_tables(parity_fixture: Callable[[str], ParityFixture]) -> None:
  recorded = parity_fixture("salary/tax_tables_fallback.expected.json.gz").cases[0].result
  ported = {str(year): {str(table): [list(row) for row in rows] for table, rows in tables.items()} for year, tables in FALLBACK_TAX_TABLES.items()}
  # Accounted's pin stops at 2026; later years are checked against Skatteverket's TXT in test_salary_scripts.
  assert {year: ported[year] for year in recorded} == recorded


def test_lookup_grid_over_the_fallback(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def call(year: Any, table: Any, column: Any, income: Any) -> Any:
    rates = tax_tables._fallback_rates(int(year), int(table), int(column)) or []
    return _guarded(lambda: tax_tables.lookup_tax_amount(int(table), int(column), to_double(income), rates))

  assert_parity(call, parity_fixture("salary/tax_lookup_grid.expected.json.gz"))


def test_lookup_over_hand_built_rates(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def call(table: Any, column: Any, income: Any, rates: Any) -> Any:
    return _guarded(lambda: tax_tables.lookup_tax_amount(int(table), int(column), to_double(income), _floats(rates)))

  assert_parity(call, parity_fixture("salary/tax_lookup_rates.expected.json.gz"))


def test_percentage_tax(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def call(income: Any, pct: Any) -> Any:
    if pct is None:
      return _decimals(tax_tables.calculate_sidoinkomst_tax(to_double(income)))
    return _decimals(tax_tables.calculate_jamkning_tax(to_double(income), to_double(pct)))

  assert_parity(call, parity_fixture("salary/tax_percentage.expected.json.gz"))


def test_calculate_salary(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def call(input_: Any, config: Any, pairs: Any) -> Any:
    inp = _floats(input_)
    year = int(inp["paymentDate"][:4])
    # Accounted bundles 2026 only; Fortknox's own 2027 tables are not part of the comparison.
    rates = [r for table, column in pairs for r in (tax_tables._fallback_rates(year, int(table), int(column)) or [])] if year == 2026 else []
    return _guarded(lambda: calculation_engine.calculate_salary(inp, _floats(config), rates))

  assert_parity(call, parity_fixture("salary/calculate_salary.expected.json.gz"))


def test_monthly_base_salary(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(lambda inp: _decimals(calculation_engine.monthly_base_salary(_floats(inp))), parity_fixture("salary/monthly_base_salary.expected.json.gz"))


def test_derive_absence_line_items(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(
    lambda inp: _guarded(lambda: derive_absence_line_items.derive_absence_line_items(**_snake(_floats(inp)))),
    parity_fixture("salary/derive_absence.expected.json.gz"),
  )


def test_sjukloneperioder(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def call(dates: Any, workdays: Any) -> Any:
    w = _floats(workdays)
    return _decimals(
      {
        "tolerance": derive_absence_line_items.sjukloneperiod_gap_tolerance(w),
        "segments": derive_absence_line_items.build_sjukloneperioder(dates, w),
      }
    )

  assert_parity(call, parity_fixture("salary/sjukloneperioder.expected.json.gz"))


def test_calendar_leave(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(
    lambda inp: _guarded(lambda: calendar_leave.calendar_leave_deduction(**_snake(_floats(inp)))),
    parity_fixture("salary/calendar_leave.expected.json.gz"),
  )


def test_leave_deductions(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def call(*args: Any) -> Any:
    doubles = [to_double(a) for a in args]
    return _decimals(
      {
        "vab": derive_absence_line_items.calculate_vab_deduction(*doubles),
        "parental": derive_absence_line_items.calculate_parental_leave_deduction(*doubles),
      }
    )

  assert_parity(call, parity_fixture("salary/leave_deductions.expected.json.gz"))
