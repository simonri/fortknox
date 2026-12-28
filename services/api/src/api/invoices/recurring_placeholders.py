"""Placeholders a recurring schedule may use in its notes and line descriptions (port of
src/lib/invoices/recurring-placeholders.ts, ported early by invoicing.api.02).

Substituted when the invoice is spawned (cron or "Skapa faktura nu"), never when the schedule is saved, so "Fakturan
avser {månad} {år}" reads differently on every generated faktura. Same {key} syntax and matcher as the invoice email
texts (api.mailer.user_text.apply_placeholders). Swedish keys on purpose: the customer never sees the key.
"""

from datetime import date, timedelta
from typing import Literal

from api.common.js_regex import js_re
from api.invoices.recurring_run_date import iso_from_parts, last_day_of_month, parse_iso_date
from api.mailer.user_text import apply_placeholders

RECURRING_PLACEHOLDER_KEYS = ("månad", "nästa månad", "föregående månad", "år", "periodstart", "periodslut", "nästa periodstart")

# The keys that only resolve when the schedule has a period_start.
RECURRING_PERIOD_PLACEHOLDER_KEYS = ("periodstart", "periodslut", "nästa periodstart")

_MONTH_NAMES = {
  "sv": ("januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti", "september", "oktober", "november", "december"),
  "en": ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"),
}

# Swedish, user-facing: shown by the API and the dialog.
PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE = "Ange Periodstart för att kunna använda {periodstart}, {periodslut} och {nästa periodstart}."


def _shift_months(iso: str, months: int) -> tuple[int, int, int]:
  parts = parse_iso_date(iso)
  if parts is None:
    raise ValueError(f"invalid ISO date: {iso}")
  year, month0, day = parts
  total = month0 + months
  return year + total // 12, total % 12, day


def advance_period_start(period_start: str, interval_months: int) -> str:
  """period_start one interval later, keeping the stored day clamped to the target month's length."""
  year, month0, day = _shift_months(period_start, interval_months)
  return iso_from_parts(year, month0, min(day, last_day_of_month(year, month0)))


def previous_period_start(period_start: str, interval_months: int) -> str:
  """period_start one interval earlier: the inverse of advance_period_start, for a run whose draft was removed before it
  was issued (crm#1285). Exact unless the forward step clamped a day 29-31 into a shorter month."""
  return advance_period_start(period_start, -interval_months)


def period_end_inclusive(period_start: str, interval_months: int) -> str:
  """Last day of the period: the day before the next period starts."""
  nxt = parse_iso_date(advance_period_start(period_start, interval_months))
  if nxt is None:
    raise ValueError(f"invalid period start: {period_start}")
  year, month0, day = nxt
  return (date(year, month0 + 1, day) - timedelta(days=1)).isoformat()


def build_recurring_placeholder_values(*, run_date: str, period_start: str | None, interval_months: int, lang: Literal["sv", "en"]) -> dict[str, str]:
  run = parse_iso_date(run_date)
  if run is None:
    raise ValueError(f"invalid run date: {run_date}")
  names = _MONTH_NAMES[lang]
  values = {
    "månad": names[_shift_months(run_date, 0)[1]],
    "nästa månad": names[_shift_months(run_date, 1)[1]],
    "föregående månad": names[_shift_months(run_date, -1)[1]],
    "år": str(run[0]),
  }
  if period_start:
    values["periodstart"] = period_start
    values["periodslut"] = period_end_inclusive(period_start, interval_months)
    values["nästa periodstart"] = advance_period_start(period_start, interval_months)
  return values


def apply_recurring_placeholders[T: (str | None)](text: T, values: dict[str, str]) -> T:
  """Substitute into one user text; None passes through unchanged."""
  if not isinstance(text, str):
    return text
  return apply_placeholders(text, values)  # type: ignore[return-value]


_PERIOD_TOKEN = js_re(r"\{\s*(" + "|".join(k.replace(" ", r"\s+") for k in RECURRING_PERIOD_PLACEHOLDER_KEYS) + r")\s*\}", "i")


def mentions_period_placeholder(texts: list[str | None]) -> bool:
  """True when any of the texts uses a period placeholder."""
  return any(isinstance(t, str) and _PERIOD_TOKEN.search(t) is not None for t in texts)


def period_placeholder_problem(*, notes: str | None, item_descriptions: list[str | None], period_start: str | None) -> str | None:
  """After merging a partial update with the stored row, the texts in effect must not use a period placeholder unless
  a period_start is in effect too: the Swedish message to reject with, or None."""
  if period_start:
    return None
  return PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE if mentions_period_placeholder([notes, *item_descriptions]) else None
