"""INK2S 4.6a (SRU 7654): schablonintäkt on the periodiseringsfonder the company held at beskattningsårets ingång (IL 30 kap.
6 a §). Port of src/lib/reports/ink2/schablonintakt.ts, ported early by tax.api.01.

A tax-only item: nothing is booked, so it can only come from the opening balances.

Base: the opening balance of the accounts INK2R 2.29 reports (7321, BAS 2110-2139), read from the same trial balance as the
rest of the form. A fond avsatt in this year's bokslut has no opening balance and yields nothing; a fond återförd during
the year still yields it in full.

The rule (IL 30 kap. 6 a §, Skatteverket SKV 294 punkt 4.6 a):

- Rate: statslåneräntan at the end of November of the year before the calendar year in which the beskattningsår ENDS, at
  least 0,5 %. Only the end date picks the rate, so a brutet räkenskapsår uses the same rate as every other year closing in
  that calendar year.
- A beskattningsår longer or shorter than twelve months is adjusted "i motsvarande mån". Neither the law nor Skatteverket
  says how to count; whole calendar months over twelve is Accounted's inference.
- Whole kronor with the öre dropped. No source decides truncation over rounding for this row; dropping öre is what the rest
  of the form does.

Fail closed. The amount is left at 0 with a warning naming the base when:

- The year does not start on the first day of a month and end on the last day of one (no source says how a part month
  counts), or is not 1 to 18 whole months.
- The year started before 2019, when the rule still was 72 % of another year's rate.
- The rate for the closing year is not in the table yet.
- A fond account opens with a debit balance (a fond is a credit balance; a debit one is a booking error the form must not
  net away).

A missing figure the declaration says must be entered by hand is better than a wrong one in a tax return.
"""

import calendar
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from api.closing import service as closing
from api.money import sum_ore
from api.tax.ink2.account_mappings import is_account_in_mapping
from api.tax.ink2.balances import HALF_ORE, amount_of, opening_net_credit, whole_kronor
from api.tax.ink2.periodiseringsfond_uppraekning import PERIODISERINGSFOND_MAPPING

_LEFT_OUT = "Räkna ut schablonintäkten och ange den i punkt 4.6a i Skatteverkets e-tjänst: punkt 4.15/4.16 och 1.1/1.2 här är utan den."

# The current wording of IL 30 kap. 6 a § applies to years starting from here (SFS 2018:1206).
_FIRST_START_OF_CURRENT_RULE = "2019-01-01"

# BFL 3 kap. 3 §: a räkenskapsår is at most eighteen months.
_MAX_MONTHS = 18

_ISO = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")


@dataclass(frozen=True, slots=True)
class PeriodiseringsfondSchablonintakt:
  # Whole kronor for 4.6a; 0 when there is nothing to declare or it was not computed.
  amount: int = 0
  # Sum of the fonder at beskattningsårets ingång, whole kronor.
  opening_fonder: int = 0
  # Swedish, one per reason the amount was left for the user.
  warnings: list[str] = field(default_factory=list)


def whole_months_in_tax_year(period_start: str, period_end: str) -> int | None:
  """Whole calendar months in a beskattningsår that starts on the first day of a month and ends on the last day of one;
  None for any other year, where the proportional adjustment is not settled."""
  start = _ISO.fullmatch(period_start)
  end = _ISO.fullmatch(period_end)
  if not start or not end:
    return None
  start_year, start_month, start_day = map(int, start.groups())
  end_year, end_month, end_day = map(int, end.groups())
  if not (1 <= start_month <= 12 and 1 <= end_month <= 12):
    return None
  if start_day != 1 or end_day != calendar.monthrange(end_year, end_month)[1]:
    return None
  months = (end_year - start_year) * 12 + (end_month - start_month) + 1
  return months if 1 <= months <= _MAX_MONTHS else None


def _schablonintakt_whole_kronor(base: Decimal, rate: Decimal, months: int) -> int:
  """base x rate x months / 12 in whole kronor, öre dropped. Integer math in öre and basis points."""
  # öre x (basis points / 10 000) x (months / 12) / 100 öre per krona.
  return int(base * 100) * int(rate * 10_000) * months // 12_000_000


def compute_periodiseringsfond_schablonintakt(rows: Iterable[Mapping[str, Any]], period_start: str, period_end: str) -> PeriodiseringsfondSchablonintakt:
  # Credit-positive opening balance per fond account.
  openings = [
    (row["account_number"], opening)
    for row in rows
    if is_account_in_mapping(row["account_number"], PERIODISERINGSFOND_MAPPING) and abs(opening := opening_net_credit(row)) >= HALF_ORE
  ]
  if not openings:
    return PeriodiseringsfondSchablonintakt()

  debit_opened = [account for account, opening in openings if opening < 0]
  if debit_opened:
    return PeriodiseringsfondSchablonintakt(
      warnings=[
        f"Konto {', '.join(debit_opened)} (periodiseringsfond) har ett ingående debetsaldo, så schablonintäkten på periodiseringsfonder "
        + f"kan inte räknas ut automatiskt. Kontrollera bokföringen på kontot. {_LEFT_OUT}"
      ]
    )

  base = sum_ore([opening for _, opening in openings])
  opening_fonder = whole_kronor(base)

  def not_computed(reason: str) -> PeriodiseringsfondSchablonintakt:
    return PeriodiseringsfondSchablonintakt(
      opening_fonder=opening_fonder, warnings=[f"Periodiseringsfonderna var {opening_fonder} kr vid beskattningsårets ingång{reason} {_LEFT_OUT}"]
    )

  months = whole_months_in_tax_year(period_start, period_end)
  if months is None:
    return not_computed(
      ". Schablonintäkten räknas bara ut automatiskt när räkenskapsåret börjar den första dagen i en månad, slutar den sista dagen "
      + "i en månad och är högst 18 månader."
    )
  if period_start < _FIRST_START_OF_CURRENT_RULE:
    return not_computed(". Schablonintäkten räknas inte ut automatiskt för räkenskapsår som börjat före 2019.")

  # The rate table is keyed by the calendar year the beskattningsår ends in and holds statslåneräntan of 30 November the
  # year before, already floored.
  closing_year = int(period_end[:4])
  try:
    rate = amount_of(closing.get_schablonintakt_rate(closing_year))
  except closing.SchablonintaktRateNotConfiguredError:
    return not_computed(
      f", men statslåneräntan den 30 november {closing_year - 1}, som styr schablonintäkten för räkenskapsår som slutar {closing_year}, är inte inlagd."
    )

  # The months/12 adjustment is an inference, so a year it touched says so.
  warnings = (
    []
    if months == 12
    else [f"Schablonintäkten i punkt 4.6a är justerad för ett räkenskapsår på {months} månader ({months}/12 av helårsbeloppet). Kontrollera beloppet."]
  )
  return PeriodiseringsfondSchablonintakt(_schablonintakt_whole_kronor(base, rate, months), opening_fonder, warnings)
