"""NE R43, the year's schablonavdrag for egenavgifter (src/lib/bokslut/enskild-firma/egenavgifter-calculator.ts)."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal

from api.closing.enskild_firma.types import EfDeclarationItem
from api.money import js_math_round, round_ore, to_double, whole_krona_percentage

EGENAVGIFTER_FULL = Decimal("0.2897")
"""Full egenavgifter rate (active business, 7 karensdagar, below the age limit of EGENAVGIFTER_PENSIONER)."""
EGENAVGIFTER_PENSIONER = Decimal("0.1021")
"""Reduced rate, ålderspensionsavgift only, for someone who has turned 67 at the start of the beskattningsår
(socialavgiftslagen 3 kap 15 §); someone born 1937 or earlier pays none. Inkomstår 2026: born 1938-1958 (Skatteverket, belopp
och procent)."""
SLP_FOR_PASSIVE = Decimal("0.2426")
"""Passive business uses the SLP rate instead."""

# Schablonavdrag (R43 in the NE-bilaga).
SCHABLONAVDRAG_FULL = Decimal("0.25")
SCHABLONAVDRAG_PENSIONER = Decimal("0.1")
SCHABLONAVDRAG_PASSIVE = Decimal("0.2")

type EgenavgiftCategory = Literal["full", "pensioner", "passive"]

_RATES: Mapping[str, tuple[Decimal, Decimal]] = {
  "full": (SCHABLONAVDRAG_FULL, EGENAVGIFTER_FULL),
  "pensioner": (SCHABLONAVDRAG_PENSIONER, EGENAVGIFTER_PENSIONER),
  "passive": (SCHABLONAVDRAG_PASSIVE, SLP_FOR_PASSIVE),
}


def calculate_egenavgifter(input_: Mapping[str, Any]) -> EfDeclarationItem:
  """NE R43 from R42. `input_`: surplus_before_egenavgifter (NE R42, överskott före årets avdrag för egenavgifter) and category
  ('full' when absent). The schablonavdrag in R43 is at most 25 % of "det resultat som näringsverksamheten visar före ruta
  R43" (Skatteverket, NE hjälptext R43).

  Never produces a journal entry: egenavgifter for an enskild firma are paid personally by the owner via Inkomstdeklaration 1,
  not by the business."""
  category = input_.get("category") or "full"
  schablon, avgifter = _RATES[category]

  # A caller's sum of doubles can drift just under a whole krona and take the schablonavdrag a krona low (#2597).
  r42 = round_ore(input_["surplus_before_egenavgifter"])
  net_surplus = max(Decimal(0), r42)
  schablon_percent = int(schablon * 100)
  schablonavdrag = int(whole_krona_percentage(net_surplus, schablon_percent))

  warnings: list[str] = []
  if category == "full" and net_surplus > 40_000:
    warnings.append(
      "För aktiv näringsverksamhet med överskott > 40 000 kr ges en automatisk nedsättning av egenavgifterna (7,5 %, max 15 000 kr/år) av Skatteverket."
    )
  if r42 <= 0:
    warnings.append("Inget överskott att beräkna egenavgifter på.")

  return {
    "kind": "egenavgifter",
    "label": "Egenavgifter: schablonavdrag",
    "description": f"Schablonavdrag {schablon_percent} % av överskottet före avdrag för egenavgifter (NE R42). Fylls i i R43. "
    + "Faktiska avgifter beräknas av Skatteverket.",
    "amount": schablonavdrag,
    "ne_ruta": "R43",
    "computation": {
      "category": category,
      "surplusBeforeEgenavgifter": r42,
      # R42 when positive, else 0: what the schablon applies to.
      "netSurplusForSchablon": net_surplus,
      "schablonavdragRate": schablon,
      "schablonavdrag": schablonavdrag,
      "egenavgifterRate": avgifter,
      # For planning only; the exact amount is set by Skatteverket.
      "estimatedEgenavgifter": int(js_math_round(to_double(net_surplus) * to_double(avgifter))),
    },
    "warnings": warnings,
  }
