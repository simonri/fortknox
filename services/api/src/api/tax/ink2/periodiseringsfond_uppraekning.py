"""INK2S 4.6d (SRU 7673): the uppräkning on periodiseringsfonder återförda in a beskattningsår that began after 2020-12-31.
Port of src/lib/reports/ink2/periodiseringsfond-uppraekning.ts, ported early by tax.api.01.

A fond set aside while bolagsskatten was higher is taken back to tax at more than its booked amount
(övergångsbestämmelser to SFS 2018:1206; Skatteverket, "Periodiseringsfond" for aktiebolag):

  avsättning for a beskattningsår that began   återförs med
  before 2019-01-01                             106 %
  2019-01-01 to 2020-12-31                      104 %
  after 2020-12-31                              100 %

The booked återföring is already in the result (INK2R 3.21); 4.6d takes only the uppräknade part (Skatteverket's example:
60 000 kr at 104 % gives 2 400 kr on 4.6d). The oldest fond is always the one återförd first, for tax, whichever fond
account the återföring was booked on.

Fail closed, like the schablonintäkt: the amount is 0 with a warning that names the base when the rule cannot be settled
from the books:

- This beskattningsår began before 2021-01-01 (the uppräkning was then 103 % for the oldest fonder).
- A fond held at the year's start has no avsättningsår in its account number (211x), so the oldest-first order is unknown.
- The beskattningsår a fond was set aside for cannot be told apart between two readings that give different rates (see
  tax_year_start_for).

A missing figure the declaration says must be entered by hand is better than a wrong one in a tax return.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from api.common.js_json import js_number
from api.money import round_ore
from api.tax.ink2.account_mappings import INK2R_ACCOUNT_MAPPINGS, is_account_in_mapping
from api.tax.ink2.balances import HALF_ORE, closing_net_debit, opening_net_credit, whole_kronor
from api.tax.ink2.periodiseringsfond_cohort import cohort_year_from_account

PERIODISERINGSFOND_MAPPING = next(m for m in INK2R_ACCOUNT_MAPPINGS if m.sru_code == "7321")

# The uppräkning rule as Skatteverket states it applies to återföring in years from here.
_FIRST_START_OF_CURRENT_RULE = "2021-01-01"

_LEFT_OUT = "Räkna ut det uppräknade beloppet och ange det i punkt 4.6d i Skatteverkets e-tjänst: punkt 4.15/4.16 och 1.1/1.2 här är utan det."


@dataclass(frozen=True, slots=True)
class FondMovement:
  """One fond account, credit-positive: opening at the year's start, closing at its end."""

  account_number: str
  opening: Decimal
  closing: Decimal

  @property
  def reversed(self) -> Decimal:
    """What fell over the year. A fond is a credit balance."""
    return max(Decimal(0), self.opening - max(Decimal(0), self.closing))


@dataclass(frozen=True, slots=True)
class FondUppraekningRow:
  account_number: str
  cohort_year: int
  # First day of the beskattningsår the fond was set aside for.
  tax_year_start: str
  # The part of this year's återföring that, oldest first, falls on this fond.
  reversed: Decimal
  # 6, 4 or 0.
  uplift_percent: int


@dataclass(frozen=True, slots=True)
class PeriodiseringsfondUppraekning:
  # Whole kronor for 4.6d; 0 when there is none or it was not computed.
  amount: int = 0
  # This year's återföring in total, whole kronor.
  reversed: int = 0
  rows: list[FondUppraekningRow] = field(default_factory=list)
  # Swedish, one per reason the amount was left for the user or needs a look.
  warnings: list[str] = field(default_factory=list)


def uplift_percent_for_tax_year_start(tax_year_start: str) -> int:
  """The uppräkning in percent for a fond set aside for a beskattningsår that began on `tax_year_start`."""
  if tax_year_start < "2019-01-01":
    return 6
  return 4 if tax_year_start < _FIRST_START_OF_CURRENT_RULE else 0


def tax_year_start_for(cohort_year: int, fiscal_years: Iterable[tuple[str, str]], current_start: str) -> str | list[str]:
  """The first day of the beskattningsår a fond on a cohort account was set aside for, or the ambiguous readings (a list).

  The product names a fond after the year its räkenskapsår ENDS in, so the räkenskapsår in the books that ends in the
  cohort year is the answer. A fond older than the books has no such year: the company's current layout is assumed (a
  calendar year starts on 1 January of the cohort year, a brutet år the year before), and the answer is refused when the
  other reading would give a different rate."""
  starts = sorted({start for start, end in fiscal_years if end[:4] == str(cohort_year)})
  if starts:
    return starts[0] if len({uplift_percent_for_tax_year_start(start) for start in starts}) == 1 else starts
  month_day = current_start[5:]
  calendar_reading = f"{cohort_year}-01-01"
  assumed = calendar_reading if month_day == "01-01" else f"{cohort_year - 1}-{month_day}"
  if uplift_percent_for_tax_year_start(assumed) != uplift_percent_for_tax_year_start(calendar_reading):
    return sorted({assumed, calendar_reading})
  return assumed


def fond_movements_from_trial_balance(rows: Iterable[Mapping[str, Any]]) -> list[FondMovement]:
  """The fond accounts INK2R 2.29 reports (BAS 2110-2139) as movements over the year, credit-positive, read from the
  closed books' trial balance."""
  return [
    FondMovement(row["account_number"], opening_net_credit(row), -closing_net_debit(row))
    for row in rows
    if is_account_in_mapping(row["account_number"], PERIODISERINGSFOND_MAPPING)
  ]


def has_fond_reversal(funds: Iterable[FondMovement]) -> bool:
  """True when a fond held at the year's start fell over the year: there is an återföring to look at."""
  return any(fund.opening >= HALF_ORE and fund.reversed >= HALF_ORE for fund in funds)


def _uplift_whole_kronor(rows: Iterable[FondUppraekningRow]) -> int:
  """Whole kronor, öre dropped; integer öre math so no product lands under a krona."""
  return sum(int(row.reversed * 100) * row.uplift_percent for row in rows) // 10_000


def compute_periodiseringsfond_uppraekning(
  *, funds: Iterable[FondMovement], period_start: str, fiscal_years: Sequence[tuple[str, str]]
) -> PeriodiseringsfondUppraekning:
  # A fond set aside this year opens at 0 and adds nothing here.
  held = [fund for fund in funds if fund.opening >= HALF_ORE]
  reversed_total = sum((fund.reversed for fund in held), Decimal(0))
  reversed_kronor = whole_kronor(reversed_total)
  if reversed_total < HALF_ORE:
    return PeriodiseringsfondUppraekning()

  def not_computed(reason: str) -> PeriodiseringsfondUppraekning:
    return PeriodiseringsfondUppraekning(
      reversed=reversed_kronor, warnings=[f"Periodiseringsfonder på {reversed_kronor} kr har återförts i år{reason} {_LEFT_OUT}"]
    )

  if period_start < _FIRST_START_OF_CURRENT_RULE:
    return not_computed(". Uppräkningen räknas inte ut automatiskt för räkenskapsår som börjat före 2021.")

  undated = [fund.account_number for fund in held if cohort_year_from_account(fund.account_number) is None]
  if undated:
    return not_computed(
      f", och konto {', '.join(undated)} saknar avsättningsår i kontonumret, så det går inte att avgöra vilken fond som är äldst och återförs först."
    )

  dated: list[tuple[str, FondMovement, int]] = []
  for fund in held:
    cohort_year = cohort_year_from_account(fund.account_number) or 0
    start = tax_year_start_for(cohort_year, fiscal_years, period_start)
    if isinstance(start, list):
      return not_computed(
        f", och fonden på konto {fund.account_number} ({cohort_year}) kan vara avsatt för ett beskattningsår som började "
        + f"{' eller '.join(start)}, vilket ger olika uppräkning."
      )
    dated.append((start, fund, cohort_year))

  # Oldest first, for tax, whatever account the booking used.
  dated.sort(key=lambda entry: (entry[0], entry[1].account_number))
  remaining = reversed_total
  rows: list[FondUppraekningRow] = []
  booked_out_of_order = False
  for start, fund, cohort_year in dated:
    if remaining < HALF_ORE:
      break
    share = min(remaining, fund.opening)
    remaining -= share
    row = FondUppraekningRow(fund.account_number, cohort_year, start, round_ore(share), uplift_percent_for_tax_year_start(start))
    rows.append(row)
    booked_out_of_order = booked_out_of_order or abs(fund.reversed - row.reversed) >= HALF_ORE

  warnings: list[str] = []
  # The books took a younger fond before an older one: the form follows the oldest-first rule, and the fond left in the
  # books is then younger for tax than its account says, which moves its sexårsgräns.
  if booked_out_of_order:
    shares = ", ".join(f"{js_number(float(row.reversed))} kr från fonden {row.cohort_year}" for row in rows)
    warnings.append(
      "Återföringen är bokförd på en yngre periodiseringsfond än den äldsta. Skattemässigt återförs alltid den äldsta fonden "
      + f"först, så punkt 4.6d räknas så: {shares}. Kontrollera vilka fonder som finns kvar och när de ska återföras."
    )
  return PeriodiseringsfondUppraekning(amount=_uplift_whole_kronor(rows), reversed=reversed_kronor, rows=rows, warnings=warnings)
