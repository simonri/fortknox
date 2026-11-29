"""Which pay month a salary run gets when the caller names none (port of src/lib/salary/next-run-period.ts, ported
early by salary.api.02).

The rule, shared by every caller that sends no period (the dashboard's one-click creation, the API, MCP): the month
after the latest live run; with no live run, the month `now` falls in. A corrected run is not live (its correction
carries the period), the same exclusion the create route's duplicate check uses.
"""

import math
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, TypedDict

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
  """`now` is read in local time (the server's zone), as the TS read it with the local getters."""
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
    return {"period_year": now.year, "period_month": now.month}
  if latest["period_month"] == 12:
    return {"period_year": latest["period_year"] + 1, "period_month": 1}
  return {"period_year": latest["period_year"], "period_month": latest["period_month"] + 1}
