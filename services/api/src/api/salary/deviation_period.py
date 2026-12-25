"""Avvikelseperiod: the calendar window a salary run reads its deviations from (port of
src/lib/salary/deviation-period.ts, ported early by salary.api.01).

The fixed salary belongs to the pay month; the deviations to the same month or the month before. The window is
snapshotted on the run (salary_runs.deviation_period_start/_end) when it is created; NULL columns mean the pay month.
"""

import calendar
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.rows import pg_row
from api.common.dates import add_days_iso

SALARY_DEVIATION_PERIOD_SETTINGS = ("same_month", "previous_month")
type SalaryDeviationPeriodSetting = Literal["same_month", "previous_month"]

DEVIATION_WINDOW_MAX_DAYS = 62

_ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


@dataclass(frozen=True, slots=True)
class DateWindow:
  start: str
  end: str


class SalaryDeviationPeriodError(Exception):
  """Raised by the resolver and the overlap guard; routes map the code to the registry (400 / 409)."""

  def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
    super().__init__(message)
    self.name = "SalaryDeviationPeriodError"
    self.code = code
    self.details = details or {}


def is_salary_deviation_period_setting(value: Any) -> bool:
  return isinstance(value, str) and value in SALARY_DEVIATION_PERIOD_SETTINGS


def month_window(year: int, month: int) -> DateWindow:
  """First and last day of a calendar month, ISO dates."""
  return DateWindow(start=f"{year}-{month:02d}-01", end=date(year, month, calendar.monthrange(year, month)[1]).isoformat())


def previous_month(year: int, month: int) -> tuple[int, int]:
  return (year - 1, 12) if month == 1 else (year, month - 1)


def default_deviation_window(period_year: int, period_month: int, setting: str) -> DateWindow:
  if setting == "previous_month":
    return month_window(*previous_month(period_year, period_month))
  return month_window(period_year, period_month)


def _iso(value: Any) -> str | None:
  if value is None:
    return None
  return value.isoformat() if isinstance(value, date) else str(value)


def run_deviation_window(run: dict[str, Any]) -> DateWindow:
  """The effective window of an existing run: stored bounds win, else the pay month."""
  start, end = _iso(run.get("deviation_period_start")), _iso(run.get("deviation_period_end"))
  if start and end:
    return DateWindow(start=start, end=end)
  return month_window(int(run["period_year"]), int(run["period_month"]))


def has_custom_deviation_window(run: dict[str, Any]) -> bool:
  effective = run_deviation_window(run)
  pay = month_window(int(run["period_year"]), int(run["period_month"]))
  return effective.start != pay.start or effective.end != pay.end


def _days_inclusive(start: str, end: str) -> int:
  return (date.fromisoformat(end) - date.fromisoformat(start)).days + 1


def _parse(value: str) -> date | None:
  try:
    return date.fromisoformat(value)
  except ValueError:
    return None


def validate_explicit_window(start: Any, end: Any) -> DateWindow:
  """An explicit window from an API caller: both bounds, ISO dates, real, not inverted, at most two months."""

  def invalid(reason: str) -> SalaryDeviationPeriodError:
    return SalaryDeviationPeriodError(
      "SALARY_RUN_DEVIATION_PERIOD_INVALID",
      f"Invalid deviation period: {reason}",
      {"reason": reason, "deviation_period_start": start, "deviation_period_end": end},
    )

  if not isinstance(start, str) or not isinstance(end, str):
    raise invalid("deviation_period_start and deviation_period_end must both be set")
  if not _ISO_DATE_RE.fullmatch(start) or not _ISO_DATE_RE.fullmatch(end):
    raise invalid("dates must be YYYY-MM-DD")
  start_d, end_d = _parse(start), _parse(end)
  if start_d is None or end_d is None:
    raise invalid("dates must be real calendar dates")
  if start_d > end_d:
    raise invalid("deviation_period_start must not be after deviation_period_end")
  if _days_inclusive(start, end) > DEVIATION_WINDOW_MAX_DAYS:
    raise invalid(f"the window must not exceed {DEVIATION_WINDOW_MAX_DAYS} days")
  return DateWindow(start=start, end=end)


@dataclass(frozen=True, slots=True)
class ResolvedDeviationWindow:
  window: DateWindow
  source: Literal["explicit", "setting"]
  setting: str


async def resolve_deviation_window_for_new_run(
  session: AsyncSession,
  company_id: Any,
  *,
  period_year: int,
  period_month: int,
  explicit_start: str | None = None,
  explicit_end: str | None = None,
) -> ResolvedDeviationWindow:
  """Explicit dates win; otherwise company_settings.salary_deviation_period (a missing row is 'same_month'), started
  where the previous month's run stopped reading."""
  result = await attempt(session, "SELECT salary_deviation_period FROM company_settings WHERE company_id = :c", {"c": company_id})
  if result.error is not None:
    raise RuntimeError(f"Failed to load salary settings: {db_message(result.error)}")
  raw = result.rows[0].get("salary_deviation_period") if result.rows else None
  setting = raw if is_salary_deviation_period_setting(raw) else "same_month"
  has_start = explicit_start is not None and explicit_start != ""
  has_end = explicit_end is not None and explicit_end != ""
  if has_start or has_end:
    return ResolvedDeviationWindow(window=validate_explicit_window(explicit_start, explicit_end), source="explicit", setting=setting)
  window = await _start_after_previous_run(session, company_id, period_year, period_month, default_deviation_window(period_year, period_month, setting))
  return ResolvedDeviationWindow(window=window, source="setting", setting=setting)


async def _start_after_previous_run(session: AsyncSession, company_id: Any, period_year: int, period_month: int, window: DateWindow) -> DateWindow:
  """The setting's window, started the day after the window of the run of the month before when that one ended earlier.
  Otherwise the days between are read by no run: after a switch from previous_month to same_month, October's run read
  September and November's would read November, so October's absence and worked hours would be deducted, paid and
  reported nowhere. Read by November, their frånvarouppgifter go in November's AGI, the period whose pay they affect
  (Skatteverket, Teknisk beskrivning 1.1.18.2, 5.6 and 8.4). Only the run of the month before counts: a month without a
  run paid nobody. A window that would pass DEVIATION_WINDOW_MAX_DAYS stays as the setting says."""
  year, month = previous_month(period_year, period_month)
  result = await attempt(
    session,
    "SELECT period_year, period_month, deviation_period_start, deviation_period_end FROM salary_runs "
    + "WHERE company_id = :c AND period_year = :y AND period_month = :m",
    {"c": company_id, "y": year, "m": month},
  )
  if result.error is not None:
    raise RuntimeError(f"Failed to load the previous salary run: {db_message(result.error)}")
  if not result.rows:
    return window
  # An original and its corrections share one window; the latest end is the edge.
  start = add_days_iso(max(run_deviation_window(pg_row(row)).end for row in result.rows), 1)
  if start >= window.start or _days_inclusive(start, window.end) > DEVIATION_WINDOW_MAX_DAYS:
    return window
  return DateWindow(start=start, end=window.end)


def _overlap(a: DateWindow, b: DateWindow) -> bool:
  return a.start <= b.end and b.start <= a.end


async def assert_no_deviation_overlap(session: AsyncSession, company_id: Any, window: DateWindow) -> None:
  """Refuse a window that overlaps another live (non-corrected) run of the company."""
  result = await attempt(
    session,
    "SELECT id, period_year, period_month, deviation_period_start, deviation_period_end FROM salary_runs WHERE company_id = :c AND status <> 'corrected'",
    {"c": company_id},
  )
  if result.error is not None:
    raise RuntimeError(f"Failed to check deviation period overlap: {db_message(result.error)}")
  for row in (pg_row(r) for r in result.rows):
    other = run_deviation_window(row)
    if _overlap(window, other):
      raise SalaryDeviationPeriodError(
        "SALARY_RUN_DEVIATION_PERIOD_OVERLAP",
        f"Deviation period {window.start}..{window.end} overlaps salary run {row['id']} ({other.start}..{other.end})",
        {
          "conflicting_run_id": row["id"],
          "conflicting_period_year": row["period_year"],
          "conflicting_period_month": row["period_month"],
          "conflicting_window_start": other.start,
          "conflicting_window_end": other.end,
          "deviation_period_start": window.start,
          "deviation_period_end": window.end,
        },
      )
