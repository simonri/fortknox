"""Which pay month a salary run gets when the caller names none (port of src/lib/salary/next-run-period.ts, ported
early by salary.api.02, at f55bc8614 since salary.delta.03).

The rule, shared by every caller that sends no period (the dashboard's one-click creation, the API, MCP): the month
after the latest live run; with no live run, the month `now` falls in. A corrected run is not live (its correction
carries the period), the same exclusion the create route's duplicate check uses.

The file's runPeriodChoices is the Löner page's menu only, so it lives in the web copy
(apps/web/src/lib/salary/next-run-period.ts).
"""

import math
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, TypedDict

from api.common.dates import stockholm_year_month
from api.common.js_json import js_to_number


class RunPeriod(TypedDict):
  period_year: int
  period_month: int


def _number(value: Any) -> float:
  """Number(value) for the loose period values of a salary_runs row (a number or a numeric string)."""
  if isinstance(value, bool):
    return float(value)
  if isinstance(value, int | float):
    return float(value)
  if isinstance(value, str):
    return js_to_number(value)
  return math.nan


def _integer(value: float) -> int | None:
  return int(value) if math.isfinite(value) and value.is_integer() else None


def next_run_period(runs: Iterable[Mapping[str, Any]], now: datetime) -> RunPeriod:
  """`now` is read on the Swedish calendar, so the server and the browser agree around a month boundary."""
  latest: RunPeriod | None = None
  for run in runs:
    if run.get("status") == "corrected":
      continue
    year = _integer(_number(run.get("period_year")))
    month = _integer(_number(run.get("period_month")))
    if year is None or month is None or month < 1 or month > 12:
      continue
    if latest is None or year > latest["period_year"] or (year == latest["period_year"] and month > latest["period_month"]):
      latest = {"period_year": year, "period_month": month}
  if latest is None:
    today = stockholm_year_month(now)
    return {"period_year": today["year"], "period_month": today["month"]}
  if latest["period_month"] == 12:
    return {"period_year": latest["period_year"] + 1, "period_month": 1}
  return {"period_year": latest["period_year"], "period_month": latest["period_month"] + 1}


def format_run_period(period: RunPeriod) -> str:
  """ "2026-09": the form the Löner table, the run title and the start button use."""
  return f"{period['period_year']}-{period['period_month']:02d}"


# company_settings.salary_pay_day when the company has no settings row.
DEFAULT_SALARY_PAY_DAY = 25


def default_run_payment_date(period: RunPeriod, pay_day: int | None) -> str:
  """The payment date a run gets when the caller names none: the company's pay day in the run's own month.
  salary_pay_day is 1-28 by CHECK, so the date exists in every month."""
  day = DEFAULT_SALARY_PAY_DAY if pay_day is None else int(pay_day)
  return f"{format_run_period(period)}-{day:02d}"
