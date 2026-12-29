"""The figures the K10 gränsbelopp needs per inkomstår (IL 57 kap. after the 3:12 reform, SFS 2025:1361, in force from
inkomstår 2026; port of src/lib/bolaget/owner-tax/k10-parameters.ts):

- grundbelopp 4 inkomstbasbelopp for the year before the inkomstår, split per share (4 x 80 600 = 322 400 kr for 2026);
- lönebaserat utrymme 50 % of the owner's share of the löneunderlag above 8 inkomstbasbelopp (the same IBB), capped at
  50 times the owner's own cash pay;
- interest on the omkostnadsbelopp above 100 000 kr at the statslåneränta of 30 November the year before plus 9
  percentage points (2.55 + 9 = 11.55 % for 2026);
- sparat utdelningsutrymme carried forward without uplift;
- takbelopp for dividend taxed as tjänst: 90 inkomstbasbelopp of the inkomstår (7 506 000 kr for 2026).

Only years whose figures are published are here: a year missing from the table has no K10 underlag until its
statslåneränta is known. The pre-2026 rules (förenklingsregeln, huvudregeln with uplift, lönekrav) are not implemented:
the reform replaced them."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Final


@dataclass(frozen=True, slots=True)
class K10Parameters:
  income_year: int
  # Inkomstbasbelopp for the year before the inkomstår (grundbelopp, 8 IBB deduction).
  ibb_prior_year: Decimal
  # Inkomstbasbelopp for the inkomstår itself (takbelopp).
  ibb_income_year: Decimal
  # Statslåneränta on 30 November the year before, in percent.
  slr_percent: Decimal


# The first inkomstår of the reformed rules.
K10_FIRST_YEAR: Final = 2026
# Grundbelopp: 4 IBB per company (IL 57:11 as amended).
BASIC_AMOUNT_IBB: Final = 4
# Deducted from the owner's share of the löneunderlag: 8 IBB (IL 57:16 as amended).
PAYROLL_DEDUCTION_IBB: Final = 8
# The share of the löneunderlag above the deduction that counts.
PAYROLL_SHARE: Final = Decimal("0.5")
# The lönebaserat utrymme is at most this many times the owner's own cash pay.
OWN_PAY_CAP_MULTIPLE: Final = 50
# Interest is computed on the omkostnadsbelopp above this.
COST_BASIS_THRESHOLD: Final = Decimal(100_000)
# Percentage points above the statslåneränta for the interest on the omkostnadsbelopp.
INTEREST_MARGIN_PP: Final = 9
# Dividend above the gränsbelopp is taxed as tjänst up to this many IBB.
SERVICE_CEILING_IBB: Final = 90

_PARAMETERS: Final[dict[int, K10Parameters]] = {
  2026: K10Parameters(income_year=2026, ibb_prior_year=Decimal(80_600), ibb_income_year=Decimal(83_400), slr_percent=Decimal("2.55")),
}


def k10_parameters(year: int) -> K10Parameters | None:
  return _PARAMETERS.get(year)


def supported_k10_years() -> list[int]:
  return sorted(_PARAMETERS)
