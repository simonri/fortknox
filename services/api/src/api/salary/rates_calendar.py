"""When the repository must carry next year's statutory figures (port of src/lib/salary/rates-calendar.ts).

Payroll is calculated in the payment year: a run paid on 25 January uses that year's arbetsgivaravgifter,
prisbasbelopp, statslåneränta and tax tables. Runs for January are prepared in December, so a year's figures must
ship before the year turns. They cannot ship much earlier either: the last inputs are set late in the year before
(checked 2026-09-28 against the official sources): inkomstbasbelopp in early November, the statslåneränta for
bilförmån on 30 November, the skiktgräns for statlig skatt with Skatteverket's SKV 433 (2025-12-10 for 2026), and the
tax tables with it. Hence mid-December for the rates and a few days later for the tables.

Payroll refuses a year without rates by name (SALARY_PAYROLL_CONFIG_MISSING); the capitalization threshold in
api.bookkeeping.mapping_engine falls back to its latest year with a warning. These dates drive the calendar tripwire
tests, which fail CI once a due date has passed without the next year's figures, so the gap is found in December and
not by a customer's January payroll.
"""

from dataclasses import dataclass
from datetime import datetime

from api.common.dates import stockholm_year_month, today_iso_stockholm


@dataclass(frozen=True, slots=True)
class DueDay:
  """A day of the year, month 1-12, compared on the Swedish calendar."""

  month: int
  day: int


PAYROLL_RATES_DUE = DueDay(month=12, day=15)
"""Next year's salary_payroll_config row (a migration)."""

TAX_TABLE_FALLBACK_DUE = DueDay(month=12, day=20)
"""Next year's bundled tax tables (api.salary.tax_tables_fallback). Only the emergency fallback: Skatteverket's
open-data API is the primary source."""


def is_due(due: DueDay, now: datetime) -> bool:
  """True once `due` has been reached in `now`'s own Swedish year."""
  return today_iso_stockholm(now)[5:] >= f"{due.month:02d}-{due.day:02d}"


def required_years(due: DueDay, now: datetime) -> list[int]:
  """The years the repository must carry figures for on `now`: the current year, plus the next one once `due` has
  passed."""
  year = stockholm_year_month(now)["year"]
  return [year, year + 1] if is_due(due, now) else [year]
