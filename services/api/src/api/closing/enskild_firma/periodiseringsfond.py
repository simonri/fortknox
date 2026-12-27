"""The enskild firma's periodiseringsfonder, NE R32-R34 (src/lib/bokslut/enskild-firma/periodiseringsfond-ef.ts)."""

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.closing.enskild_firma.types import EfDeclarationItem
from api.money import Number, from_double, round_ore, to_double
from api.tax.ink2.balances import amount_of

PFOND_EF_RATE = 0.30
"""EF får sätta av max 30 % av överskott (vs 25 % för AB)."""
PFOND_EF_MAX_HOLD_YEARS = 6
"""Same 6-year mandatory reversal as AB (IL 30 kap 7 §)."""


def propose_ef_pfond_avsattning(*, surplus: Decimal | int, fiscal_year: int, desired_amount: Decimal | int | None = None) -> EfDeclarationItem | None:
  """`surplus` is NE R33: the för periodiseringsfond justerade resultatet (IL 30 kap 6 §), i.e. after räntefördelning and
  återföring, before this avsättning, expansionsfond and any avdrag för egenavgifter. `desired_amount` defaults to the most."""
  base = max(0, math.floor(surplus))
  # The product in doubles, as the cap is computed in Accounted: it decides on which side of a whole krona it lands.
  most = math.floor(base * PFOND_EF_RATE)
  desired = max(0, math.floor(most if desired_amount is None else desired_amount))
  amount = min(desired, most)
  if amount == 0:
    return None

  return {
    "kind": "periodiseringsfond_avsattning",
    "label": f"Periodiseringsfond {fiscal_year}: avsättning",
    "description": "Max 30 % av överskottet före avsättning (NE-bilaga R33). Sätts av i NE-bilaga R34 (uppskjuten skatt). Bokförs inte.",
    "amount": amount,
    "ne_ruta": "R34",
    "computation": {
      "surplus": surplus,
      "rate": from_double(PFOND_EF_RATE),
      "maxAmount": most,
      "desiredAmount": desired,
      "actualAmount": amount,
      "fiscalYear": fiscal_year,
    },
    "warnings": [f"Begärt belopp ({desired} kr) översteg 30 %-taket. Avsättningen begränsades till {most} kr."] if desired > most else [],
  }


def ef_pfond_latest_return_year(cohort_year: int) -> int:
  """The last beskattningsår a fund may stay: the sixth year after the year of the avsättning (IL 30 kap 7 §)."""
  return cohort_year + PFOND_EF_MAX_HOLD_YEARS


type EfFondStatus = Literal["mandatory", "overdue", "optional", "invalid"]
"""Where a fund stands in the closing year: `mandatory` reaches its last year now, `overdue` passed it in an earlier year,
`optional` may still stay, and `invalid` is not an earlier year's fund at all (this year's avsättning is computed separately)."""


class EfFondState(TypedDict):
  cohort_year: int
  balance: Decimal
  latest_return_year: int
  status: EfFondStatus


def _is_whole(value: Any) -> bool:
  number = to_double(value)
  return math.isfinite(number) and number == math.trunc(number)


def classify_ef_pfonder(fonder: Sequence[Mapping[str, Any]], closing_year: int) -> list[EfFondState]:
  """Oldest first, because återföring takes the oldest fund first (NE-bilaga R32). One fund per avsättningsår: a repeated year is
  summed rather than dropped, and a fund without a positive balance has nothing to return."""
  by_year: dict[int, Decimal] = {}
  for fond in fonder:
    balance = amount_of(fond["balance"])
    if not _is_whole(fond["cohort_year"]) or not balance > 0:
      continue
    year = int(fond["cohort_year"])
    by_year[year] = round_ore(by_year.get(year, Decimal(0)) + balance)

  states: list[EfFondState] = []
  for year in sorted(by_year):
    latest = ef_pfond_latest_return_year(year)
    status: EfFondStatus = "optional"
    if year >= closing_year:
      status = "invalid"
    elif latest < closing_year:
      status = "overdue"
    elif latest == closing_year:
      status = "mandatory"
    states.append({"cohort_year": year, "balance": by_year[year], "latest_return_year": latest, "status": status})
  return states


def _ateforing_warnings(fond: EfFondState) -> list[str]:
  if fond["status"] == "mandatory":
    return [f"Periodiseringsfond {fond['cohort_year']} har nått 6-årsgränsen och måste återföras."]
  if fond["status"] == "overdue":
    return [
      f"Periodiseringsfond {fond['cohort_year']} skulle ha återförts senast i {fond['latest_return_year']} års deklaration. "
      + "Kontrollera att den inte redan har återförts."
    ]
  return []


def propose_ef_pfond_ateforing(
  existing_fonder: Sequence[Mapping[str, Any]], closing_year: int, *, voluntary_amount: Number | None = None
) -> list[EfDeclarationItem]:
  """`voluntary_amount` is frivillig återföring utöver det som måste återföras, taken from the oldest fund first. Funds in or past
  their last year always return in full."""
  items: list[EfDeclarationItem] = []
  voluntary_left = max(Decimal(0), round_ore(voluntary_amount or 0))
  for fond in classify_ef_pfonder(existing_fonder, closing_year):
    if fond["status"] == "invalid":
      continue
    is_mandatory = fond["status"] != "optional"
    amount = fond["balance"]
    if not is_mandatory:
      amount = min(voluntary_left, fond["balance"])
      voluntary_left -= amount
    if amount <= 0:
      continue
    items.append(
      {
        "kind": "periodiseringsfond_ateforing",
        "label": f"Periodiseringsfond {fond['cohort_year']}: återföring",
        "description": "Återförs i NE-bilaga R32.",
        "amount": amount,
        "ne_ruta": "R32",
        "computation": {
          "cohort_year": fond["cohort_year"],
          "opening_balance": fond["balance"],
          "return_amount": amount,
          "latest_return_year": fond["latest_return_year"],
          "was_mandatory": is_mandatory,
        },
        "warnings": _ateforing_warnings(fond),
      }
    )
  return items
