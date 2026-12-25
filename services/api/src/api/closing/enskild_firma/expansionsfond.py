"""The year's change in expansionsfond, NE R35-R37 (src/lib/bokslut/enskild-firma/expansionsfond-calculator.ts)."""

from decimal import Decimal
from typing import NamedTuple

from api.closing.enskild_firma.types import EfDeclarationItem
from api.money import Number, js_math_round, truncate_to_whole_kronor, whole_krona_percentage

EXPANSIONSFOND_TAX_RATE = 0.206
"""Expansionsfondsskatt 20,6 % (samma som bolagsskatten)."""
EXPANSIONSFOND_MAX_PCT_OF_KAPITALUNDERLAG = Decimal("125.94")
"""The fund may be at most 125,94 % of the kapitalunderlag at year-end (IL 34 kap)."""


class ExpansionsfondResult(NamedTuple):
  # NE R36 and R37, whole kronor.
  r36: int
  r37: int
  # The fund at the year's utgång.
  new_balance: int
  item: EfDeclarationItem | None


def calculate_expansionsfond_change(
  *,
  result_before_expansionsfond: Number,
  kapitalunderlag: Decimal | int | None = None,
  existing_balance: Number | None = None,
  desired_change: Number | None = None,
) -> ExpansionsfondResult:
  """The year's change in expansionsfond (IL 34 kap; NE R35-R37).

  Ökning: at most the room under 125,94 % of the closing kapitalunderlag and at most the överskott before it
  (`result_before_expansionsfond`, R35). Minskning: what the owner asks for, up to the fund, and never less than the part of the
  fund above the cap, which must return (Skatteverket, Expansionsfond: "måste i stället återföra det belopp som överstiger
  gränsen").

  `kapitalunderlag` is the expansionsfond's own, at beskattningsårets utgång, not the räntefördelning underlag, which is the
  previous year's closing balance (IL 33 kap). None when the owner has not entered it: an ökning is then capped to 0 and the
  fund cannot be checked against the cap. `desired_change` is positive for an ökning, negative for a minskning.

  Mechanism: en enskild näringsidkare betalar 20,6 % expansionsfondsskatt på ökningen. När fonden minskas blir beloppet inkomst
  av näringsverksamhet och de 20,6 % tillgodoräknas mot årets skatt. Tax-only mechanism, never booked."""
  max_total_balance = None if kapitalunderlag is None else int(whole_krona_percentage(max(0, kapitalunderlag), EXPANSIONSFOND_MAX_PCT_OF_KAPITALUNDERLAG))
  existing = max(0, int(truncate_to_whole_kronor(existing_balance or 0)))
  desired = int(truncate_to_whole_kronor(desired_change or 0))
  r35 = int(truncate_to_whole_kronor(result_before_expansionsfond))
  mandatory_minskning = 0 if max_total_balance is None else max(0, existing - max_total_balance)

  if desired == 0 and mandatory_minskning == 0:
    return ExpansionsfondResult(0, 0, existing, None)

  warnings: list[str] = []
  if mandatory_minskning > 0:
    asked = min(-desired, existing) if desired < 0 else 0
    actual_change = -max(mandatory_minskning, asked)
    warnings.append(
      f"Expansionsfonden ({existing} kr) är större än 125,94 % av kapitalunderlaget ({max_total_balance} kr). {mandatory_minskning} kr måste återföras i år."
    )
  elif desired > 0:
    room_under_cap = max(0, (max_total_balance or 0) - existing)
    room_under_result = max(0, r35)
    actual_change = min(desired, room_under_cap, room_under_result)
    if actual_change < desired:
      warnings.append(
        f"Ökningen får vara högst överskottet före ökning av expansionsfond (R35, {room_under_result} kr). Begärt belopp ({desired} kr) "
        + f"begränsades till {actual_change} kr."
        if room_under_result < room_under_cap
        else f"Begärt belopp ({desired} kr) översteg taket på 125,94 % av kapitalunderlaget. Avsättningen begränsades till {actual_change} kr."
      )
  else:
    actual_change = -min(-desired, existing)
    if -actual_change < -desired:
      warnings.append(f"Återföringen begränsades till befintligt saldo ({existing} kr).")

  new_balance = existing + actual_change
  # The direction is what was asked for: an ökning capped to 0 is still an ökning (R36), not a minskning. A minskning the cap
  # forces is R37.
  is_increase = mandatory_minskning == 0 and desired > 0
  tax_on_change = int(js_math_round(actual_change * EXPANSIONSFOND_TAX_RATE))
  amount = abs(actual_change)

  item: EfDeclarationItem = {
    "kind": "expansionsfond_avsattning" if is_increase else "expansionsfond_ateforing",
    "label": "Expansionsfond: ökning" if is_increase else "Expansionsfond: minskning",
    "description": (
      f"Ökning {amount} kr i NE R36, förs även till Inkomstdeklaration 1 punkt 12.1. Expansionsfondsskatt 20,6 % ({abs(tax_on_change)} kr) betalas i år."
      if is_increase
      else f"Minskning {amount} kr i NE R37, förs även till Inkomstdeklaration 1 punkt 12.2. "
      + f"Tidigare betald expansionsfondsskatt ({abs(tax_on_change)} kr) tillgodoräknas."
    ),
    "amount": amount,
    "ne_ruta": "R36" if is_increase else "R37",
    "computation": {
      "kapitalunderlag": kapitalunderlag,
      "maxTotalBalance": max_total_balance,
      "existingBalance": existing,
      "desiredChange": desired,
      "resultBeforeExpansionsfond": r35,
      # The part of the fund above the cap: it must return this year.
      "mandatoryMinskning": mandatory_minskning,
      # Signed: + ökning (R36), - minskning (R37).
      "actualChange": actual_change,
      "newBalance": new_balance,
      # Tillgodoräknas vid framtida återföring.
      "taxOnChange": tax_on_change,
    },
    "warnings": warnings,
  }
  return ExpansionsfondResult(amount if is_increase else 0, 0 if is_increase else amount, new_balance, item)
