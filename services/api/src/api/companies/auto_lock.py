"""The automatic lock (port of src/lib/company/auto-lock.ts).

"Automatisk låsning efter", company_settings.auto_lock_period_days: each calendar month is locked that many days after
it ends, by moving the company-wide lock date (bookkeeping_locked_through) to the month's last day. This is the one
definition of where the setting puts the lock date; the nightly job (Accounted's app/api/bookkeeping/auto-lock/cron)
writes it through the settings service.

A floor, on purpose: a lock date that is missing or earlier is moved up to it, a later one is left alone. A lock date
somebody moves back while the setting is on is therefore locked again the next night: reopening for a day needs no
state of its own.
"""

from typing import Any, TypedDict

from api.common.dates import add_days_iso

# The most days the setting is acted on. The API takes any positive whole number; a century back there is nothing
# left to lock, and far enough back the floor stops being a date at all.
MAX_AUTO_LOCK_DAYS = 36_500


class AutoLockSettings(TypedDict):
  auto_lock_period_days: Any
  bookkeeping_locked_through: str | None


def _previous_month_end_iso(iso: str) -> str:
  """previousMonthEndIso (lib/dates/iso.ts, platform's, not yet in api.common.dates): the last day of the month
  before the one `iso` falls in."""
  return add_days_iso(f"{iso[:7]}-01", -1)


def auto_lock_floor(today: str, days: int) -> str:
  """The newest calendar month end E with E + days <= today (YYYY-MM-DD, today as today_iso_stockholm gives it): the
  last day the automatic lock has reached. A month is locked on the day E + days itself, not the day after."""
  # E + days <= today means E lies before today - days + 1, and the newest month end before a date is the last day of
  # the month before it.
  return _previous_month_end_iso(add_days_iso(today, 1 - days))


def _is_integer(value: Any) -> bool:
  """Number.isInteger: a whole number, 30.0 included; never a bool."""
  if isinstance(value, bool):
    return False
  if isinstance(value, int):
    return True
  return isinstance(value, float) and value.is_integer()


def auto_lock_target(settings: AutoLockSettings, today: str) -> str | None:
  """The lock date the automatic lock sets for a company today, or None when there is nothing to do: the setting is
  off, or the lock date is already at or past the floor. Always later than the stored one: the lock never moves
  back."""
  days = settings["auto_lock_period_days"]
  if days is None or not _is_integer(days) or days < 1 or days > MAX_AUTO_LOCK_DAYS:
    return None
  floor = auto_lock_floor(today, int(days))
  locked_through = settings["bookkeeping_locked_through"]
  return floor if locked_through is None or locked_through < floor else None
