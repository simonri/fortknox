"""tenancy.api.03 against Node (fixtures from docs/port/tools/parity/record_tenancy_company.py): the company date,
fiscal-period and format helpers of src/lib/company/{fiscal-year,first-year-defaults,connection-iban,
compute-fiscal-period}.ts, ported in api.companies.company_helpers."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pytest
from api.common.dates import today_iso_stockholm
from api.companies import company_helpers
from api.companies.company_helpers import (
  compute_fiscal_period,
  days_between,
  derive_first_year_defaults,
  format_iban_groups,
  get_current_fiscal_year_start,
  get_previous_fiscal_year_start,
  parse_start_month_day,
  unique_connection_iban,
)
from api.money import to_double


def _is_undefined(value: Any) -> bool:
  # By class name: pytest imports tests/parity/conftest.py under its own module name as well, so the UNDEFINED the
  # fixture loader hands out is not always the api.tests.parity.conftest instance.
  return type(value).__name__ == "_Undefined"


def _defined(value: Any) -> Any:
  """A recorded `undefined` (a missing argument or key) as Python's None / a missing key."""
  if _is_undefined(value):
    return None
  if isinstance(value, dict):
    return {k: _defined(v) for k, v in value.items() if not _is_undefined(v)}
  if isinstance(value, list):
    return [_defined(v) for v in value]
  return value


def _number(value: Any) -> Any:
  """A recorded JS number as the double the TS held."""
  return to_double(value) if isinstance(value, Decimal | int) and not isinstance(value, bool) else value


def _fiscal_args(args: list[Any]) -> list[Any]:
  # The recorded instant itself: the TS reads its Stockholm calendar month (stockholmYearMonth).
  settings, today = args
  return [_defined(settings), today]


def _days_between(from_: Any, to: Any) -> int:
  return days_between(from_, to)


def _first_year(registration_date: Any, now: Any, opts: Any) -> dict[str, Any]:
  opts = _defined(opts) or {}
  result = derive_first_year_defaults(_number(_defined(registration_date)), _number(now), no_closed_period=bool(opts.get("noClosedPeriod")))
  return {"isFirstFiscalYear": result.is_first_fiscal_year, "firstYearStart": result.first_year_start}


def _fiscal_period(now_iso: str, s: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  monkeypatch.setattr(company_helpers, "_today", lambda: date.fromisoformat(today_iso_stockholm(datetime.fromisoformat(now_iso))))
  result = compute_fiscal_period(_defined(s))
  return {"error": result.error, "startStr": result.start_str, "endStr": result.end_str, "periodName": result.period_name}


def test_get_current_fiscal_year_start(parity_fixture, assert_parity) -> None:
  assert_parity(get_current_fiscal_year_start, parity_fixture("tenancy/current_fiscal_year_start.expected.json.gz"), args=_fiscal_args)


def test_get_previous_fiscal_year_start(parity_fixture, assert_parity) -> None:
  assert_parity(get_previous_fiscal_year_start, parity_fixture("tenancy/previous_fiscal_year_start.expected.json.gz"), args=_fiscal_args)


def test_days_between(parity_fixture, assert_parity) -> None:
  assert_parity(_days_between, parity_fixture("tenancy/days_between.expected.json.gz"))


def test_derive_first_year_defaults(parity_fixture, assert_parity) -> None:
  assert_parity(_first_year, parity_fixture("tenancy/derive_first_year_defaults.expected.json.gz"))


def test_parse_start_month_day(parity_fixture, assert_parity) -> None:
  assert_parity(parse_start_month_day, parity_fixture("tenancy/parse_start_month_day.expected.json.gz"), args=lambda a: [_defined(a[0])])


def test_format_iban_groups(parity_fixture, assert_parity) -> None:
  assert_parity(format_iban_groups, parity_fixture("tenancy/format_iban_groups.expected.json.gz"))


def test_unique_connection_iban(parity_fixture, assert_parity) -> None:
  assert_parity(unique_connection_iban, parity_fixture("tenancy/unique_connection_iban.expected.json.gz"), args=lambda a: [_defined(a[0])])


def test_compute_fiscal_period(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  # The clock is the recorded frozen instant (company_oracle.ts#computeFiscalPeriodAt); validatePeriodDuration and
  # parseDateParts are the bookkeeping module's, still PortStubs.
  assert_parity(lambda now, s: _fiscal_period(now, s, monkeypatch), parity_fixture("tenancy/compute_fiscal_period.expected.json.gz"))
