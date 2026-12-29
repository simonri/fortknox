"""Calendar arithmetic of the agreements (src/lib/arkiv/agreements/dates.ts): monthlySeries, ported ahead by corporate.api.05 for the
schedule of a manual agreement (stubs/corporate.csv). addDays, addMonths, daysBetween and todayIso are add_days_iso, add_months_iso,
days_between_iso and today_iso_stockholm of api.common.dates."""

from api.common.dates import add_months_iso


def monthly_series(anchor: str, step_months: int, *, from_: str, to: str, end: str | None = None, limit: int = 120) -> list[str]:
  """Dates `step_months` apart from `anchor` onwards, inside [from_, to] and never after `end`, at most `limit` tried."""
  last = end if end and end < to else to
  dates = []
  for k in range(limit):
    date = add_months_iso(anchor, k * step_months)
    if date > last:
      break
    if date >= from_:
      dates.append(date)
  return dates
