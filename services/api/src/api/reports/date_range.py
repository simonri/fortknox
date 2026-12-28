"""The optional `from_date` / `to_date` of the date-range reports, checked against the fiscal period (port of
src/lib/reports/date-range.ts)."""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from starlette.datastructures import QueryParams

_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


@dataclass(frozen=True, slots=True)
class DateRange:
  from_date: str | None = None
  to_date: str | None = None


class DateRangeError(ValueError):
  """The range is refused; str() is the 400's Swedish text."""


def parse_report_date_range(params: QueryParams, period: Mapping[str, str]) -> DateRange:
  """parseReportDateRange over the query parameters, a repeated one read as its first value (URLSearchParams.get); `period`
  carries ISO `period_start` and `period_end`. An empty value (`from_date=`) fails the format check: it must not read as a
  silent full-period request."""
  from_date, to_date = (next(iter(params.getlist(name)), None) for name in ("from_date", "to_date"))
  start, end = period["period_start"], period["period_end"]
  for name, value in (("from_date", from_date), ("to_date", to_date)):
    if value is not None and not _ISO_DATE.fullmatch(value):
      raise DateRangeError(f"{name} måste vara på formen YYYY-MM-DD.")
  for name, value in (("from_date", from_date), ("to_date", to_date)):
    if value is not None and not start <= value <= end:
      raise DateRangeError(f"{name} måste ligga inom räkenskapsåret ({start}: {end}).")
  if from_date is not None and to_date is not None and from_date > to_date:
    raise DateRangeError("from_date får inte vara efter to_date.")
  return DateRange(from_date, to_date)
