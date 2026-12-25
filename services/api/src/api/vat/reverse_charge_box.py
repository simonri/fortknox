"""The momsdeklaration box of one reverse-charge purchase (port of src/lib/vat/reverse-charge-box.ts).

The box is a property of each purchase, never of a batch: it turns on where the seller is and on whether goods or a
service was bought (swedish-vat skill 2.1-2.5; SKV 4700 rutor 20-22):
  - a service from another EU country: ruta 21 (basis 4535);
  - a service from a country outside the EU: ruta 22 (basis 4531);
  - goods from another EU country (unionsinternt förvärv): ruta 20 (basis 4515);
  - goods from outside the EU: import, reported in ruta 50/60 on the customs value, never as reverse charge;
  - a Swedish seller: omvänd betalningsskyldighet within Sweden (ruta 23-24), which nothing in a category tells apart.
When the box cannot be told the purchase is left out (bulk) or refused with the question (reverse_charge_box_ask), never
booked in ruta 21 by default. The seller's country is seller_country.py's reading, the supplier card second.

Ported ahead by banking.delta.17 for the categorize doors (stubs/banking.csv).
"""

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.bookkeeping.vat_entries import ReverseChargeKind
from api.common.js_json import js_to_number
from api.money import round_ore_double, to_double
from api.vat.country_codes import get_country_name
from api.vat.seller_country import SellerCountrySource, SellerIdentity, SellerRegion, region_of_country, seller_country, swedish_vat_number_abroad

# What a bank-booking category buys, for a seller abroad: only the categories that are plainly one or the other.
_CATEGORY_NATURE: dict[str, Literal["service", "goods"]] = {
  "expense_software": "service",
  "expense_telecom": "service",
  # Advertising, the reverse-charge marketing purchase in practice.
  "expense_marketing": "service",
  "expense_professional_services": "service",
  "expense_consumables": "goods",
  "expense_equipment": "goods",
}

type ReverseChargeBoxRefusal = Literal[
  "seller_country_unknown", "seller_in_sweden", "goods_from_outside_eu", "purchase_kind_unknown", "goods_under_swedish_vat_number"
]
# v1 takes reverse_charge_kind, the MCP tool vat_treatment variants.
type ReverseChargeBoxParam = Literal["reverse_charge_kind", "vat_treatment"]


class Bilingual(TypedDict):
  sv: str
  en: str


_REFUSAL_SV: dict[str, str] = {
  "seller_country_unknown": (
    "Säljarens land går inte att läsa på underlaget, så rutan för omvänd moms (20, 21 eller 22) kan inte avgöras. Bokför underlaget för sig och "
    + "välj rutan där."
  ),
  "seller_in_sweden": (
    "Säljaren är svensk: omvänd skattskyldighet inom Sverige (byggtjänster ruta 24, viss elektronik ruta 23) bokförs ett underlag i taget. Står "
    + "momsen på underlaget, välj momssatsen i stället."
  ),
  "goods_from_outside_eu": (
    "Varor från ett land utanför EU är import: momsen redovisas på tullvärdet i ruta 50 och 60, inte som omvänd skattskyldighet. Bokför underlaget "
    + "för sig."
  ),
  "purchase_kind_unknown": (
    "Kategorin säger inte om köpet är en vara eller en tjänst (eller om omvänd skattskyldighet gäller alls), så rutan kan inte avgöras. Välj en "
    + "mer precis kategori eller bokför underlaget för sig."
  ),
  "goods_under_swedish_vat_number": (
    "Säljaren har ett svenskt momsnummer men adress utomlands, och köpet är varor. Underlaget visar inte om varorna skickats hit från ett annat "
    + "EU-land (ruta 20) eller köpts i Sverige, där säljaren normalt tar ut svensk moms (omvänd moms i ruta 23 gäller bara vissa varor, som varor "
    + "med anknytning till en fastighet här). Bokför underlaget för sig och välj där."
  ),
}


def _refuse(reason: ReverseChargeBoxRefusal) -> dict[str, Any]:
  return {"ok": False, "reason": reason, "messageSv": _REFUSAL_SV[reason]}


def purchase_seller_region(reading: SellerIdentity | None, supplier_type: str | None = None) -> SellerRegion | None:
  """purchaseSellerRegion: the document's reading first, then the supplier card's type when it says abroad. A card's
  swedish_business is no evidence (every new card's default), so it never decides. None when nothing says."""
  read = seller_country(reading)
  if read["region"]:
    return read["region"]
  if supplier_type == "eu_business":
    return "eu"
  if supplier_type == "non_eu_business":
    return "non_eu"
  return None


def reverse_charge_box_for(region: SellerRegion | None, category: str, sellers: Sequence[SellerIdentity | None] = ()) -> dict[str, Any]:
  """reverseChargeBoxFor: the box a reverse-charge purchase in this category from a seller in this region reports ({ok:
  True, kind}), or why it cannot be told ({ok: False, reason, messageSv}). `sellers`: what the purchase's underlag read
  about its seller. Goods sold under a Swedish VAT number beside an address abroad on any of them are boxed by no region:
  they may as well have been supplied in Sweden (ML 2023:200 5 kap. 22 §, 16 kap. 5 and 6 §§, 17 kap. 24 § p. 3)."""
  if is_reverse_charge_goods(category) and any(swedish_vat_number_abroad(seller) for seller in sellers):
    return _refuse("goods_under_swedish_vat_number")
  if not region:
    return _refuse("seller_country_unknown")
  if region == "se":
    return _refuse("seller_in_sweden")
  nature = _CATEGORY_NATURE.get(category)
  if not nature:
    return _refuse("purchase_kind_unknown")
  if nature == "goods":
    return {"ok": True, "kind": "eu_goods"} if region == "eu" else _refuse("goods_from_outside_eu")
  kind: ReverseChargeKind = "eu_services" if region == "eu" else "non_eu_services"
  return {"ok": True, "kind": kind}


def is_reverse_charge_goods(category: str) -> bool:
  return _CATEGORY_NATURE.get(category) == "goods"


def confirmed_abroad_region(seller: SellerIdentity | None, category: str) -> SellerRegion | None:
  """confirmedAbroadRegion: the region a Swedish VAT number beside an address abroad gives the box once the caller has
  stated the seller is not established in Sweden for the sale (confirm_foreign_seller_vat): the address's, which boxes a
  service only (ML 2023:200 16 kap. 4 and 9 §§); goods stay unboxed. A category that says neither gets the region too, so
  its refusal asks for the purchase kind, not for a country the address names."""
  if is_reverse_charge_goods(category):
    return None
  country = swedish_vat_number_abroad(seller)
  return region_of_country(country) if country else None


def is_reverse_charge_box_param(value: Any) -> bool:
  """isReverseChargeBoxParam: a staged reverse_charge_box_param read back at approval."""
  return value in ("reverse_charge_kind", "vat_treatment") if isinstance(value, str) else False


_ASK_REASON: dict[str, Bilingual] = {
  "seller_country_unknown": {
    "sv": "inget underlag till transaktionen visar säljarens land",
    "en": "no underlag of the transaction names the seller's country",
  },
  "seller_in_sweden": {
    "sv": "underlaget visar en svensk säljare, och omvänd skattskyldighet inom Sverige (ruta 23-24) bokförs inte med en kategori",
    "en": "the underlag shows a Swedish seller, and domestic reverse charge (boxes 23-24) is not booked by category",
  },
  "goods_from_outside_eu": {
    "sv": "varor från ett land utanför EU är import, med momsen på tullvärdet i ruta 50 och 60",
    "en": "goods from outside the EU are an import, with the VAT on the customs value in boxes 50 and 60",
  },
  "purchase_kind_unknown": {
    "sv": "kategorin säger inte om köpet är en vara eller en tjänst",
    "en": "the category does not say whether goods or a service was bought",
  },
  "goods_under_swedish_vat_number": {
    "sv": (
      "underlaget visar ett svenskt momsnummer med adress utomlands, och för varor visar det inte om de skickats hit från ett annat EU-land (ruta "
      + "20) eller köpts i Sverige, där säljaren normalt tar ut svensk moms (omvänd moms i ruta 23 gäller bara vissa varor, som varor med anknytning "
      + "till en fastighet här, och bokförs inte med en kategori)"
    ),
    "en": (
      "the underlag shows a Swedish VAT number beside an address abroad, and for goods it does not show whether they were sent here from another "
      + "EU country (box 20) or bought in Sweden, where the seller normally charges Swedish VAT (reverse charge in box 23 covers only certain goods, "
      + "such as goods linked to property here, and is not booked by category)"
    ),
  },
}

_ASK_VALUES: dict[str, Bilingual] = {
  "reverse_charge_kind": {
    "sv": (
      "reverse_charge_kind \"eu_services\" (tjänst från ett annat EU-land, ruta 21), \"non_eu_services\" (tjänst från ett land utanför EU, ruta "
      + "22) eller \"eu_goods\" (varor från ett annat EU-land, ruta 20)"
    ),
    "en": (
      "reverse_charge_kind \"eu_services\" (a service from another EU country, box 21), \"non_eu_services\" (a service from outside the EU, box "
      + "22) or \"eu_goods\" (goods from another EU country, box 20)"
    ),
  },
  "vat_treatment": {
    "sv": (
      "vat_treatment \"reverse_charge_eu_services\" (ruta 21), \"reverse_charge_non_eu_services\" (ruta 22) eller \"reverse_charge_eu_goods\" " + "(ruta 20)"
    ),
    "en": "vat_treatment \"reverse_charge_eu_services\" (box 21), \"reverse_charge_non_eu_services\" (box 22) or \"reverse_charge_eu_goods\" (box 20)",
  },
}


def reverse_charge_box_ask(reason: ReverseChargeBoxRefusal, param: ReverseChargeBoxParam) -> Bilingual:
  """reverseChargeBoxAsk: the single door's refusal: why the box cannot be told, and how to name it."""
  why, values = _ASK_REASON[reason], _ASK_VALUES[param]
  return {
    "sv": f"Rutan för omvänd skattskyldighet kan inte avgöras: {why['sv']}. Ange den med {values['sv']}, "
    + "eller bokför utan omvänd skattskyldighet om köpet inte är det.",
    "en": f"The reverse-charge box cannot be told: {why['en']}. Name it with {values['en']}, " + "or book without reverse charge if the purchase is not one.",
  }


def _finite(value: Any) -> float:
  """`Number(value)`, NaN (`Number(undefined)`, no number) as 0: neither is a charge."""
  if isinstance(value, str):
    number = js_to_number(value)
  elif isinstance(value, int | float | Decimal):
    number = to_double(value)
  else:
    return 0.0
  return number if math.isfinite(number) else 0.0


def seller_charged_vat(reading: Mapping[str, Any] | None) -> float:
  """sellerChargedVat: the VAT the seller charged on the document as its reading ({totals, vatBreakdown}) states it: the
  breakdown's charged groups, else the total's VAT; 0 when it shows none."""
  breakdown = (reading or {}).get("vatBreakdown")
  groups = breakdown if isinstance(breakdown, list) else []
  charged = [amount for group in groups if (amount := _finite(group.get("amount") if isinstance(group, Mapping) else None)) > 0]
  if charged:
    total = 0.0
    for amount in charged:
      total += amount
    return round_ore_double(total)
  totals = (reading or {}).get("totals")
  total = _finite(totals.get("vatAmount") if isinstance(totals, Mapping) else None)
  return round_ore_double(total) if total > 0 else 0


# The caller's explicit word, on a categorize door, that the VAT the underlag shows is another country's VAT the seller
# charged in error (crm#1765): the purchase is then the buyer's to tax in Sweden (ML 2023:200 16 kap. 9 §), on everything
# the seller was paid (8 kap. 2, 3 and 13 §§), and that VAT is never ingående moms (13 kap. 4 §, 2 kap. 12 §).
FOREIGN_SELLER_VAT_FLAG = "confirm_foreign_seller_vat"

# What the approver and the agent are told on a booking made under the flag.
FOREIGN_SELLER_VAT_NOTE: Bilingual = {
  "sv": (
    "Momsen som säljaren debiterat är inte avdragsgill i Sverige: den ingår i kostnaden och i underlaget för den omvända momsen. Be säljaren om en "
    + "kreditfaktura på momsen och ge dem ert momsregistreringsnummer (VAT-nummer)."
  ),
  "en": (
    "The VAT the seller charged is not deductible in Sweden: it is part of the cost and of the reverse-charge basis. Ask the seller for a credit "
    + "note for the VAT and give them your VAT number."
  ),
}


def swedish_vat_number_abroad_note(address_country: str) -> Bilingual:
  """swedishVatNumberAbroadNote: added when the seller's VAT number is Swedish and its address abroad: the approver reads
  what the caller has stated (ML 2023:200 16 kap. 4 §)."""
  return {
    "sv": f"Säljaren har ett svenskt momsnummer men adress i {get_country_name(address_country, 'sv')}: bokfört på uppgiften att "
    + "säljaren inte är etablerad i Sverige för den här försäljningen.",
    "en": f"The seller has a Swedish VAT number but an address in {get_country_name(address_country, 'en')}: booked on the "
    + "statement that the seller is not established in Sweden for this sale.",
  }


# Added when the charge is 25 % of the price, the Swedish rate: the document cannot tell whose VAT it is.
FOREIGN_SELLER_VAT_RATE_WARNING: Bilingual = {
  "sv": (
    "Momsen på underlaget är 25 % av priset, samma sats som svensk moms. Kontrollera att det är utländsk moms: svensk moms bokförs med momssatsen "
    + "som ingående moms, inte med omvänd skattskyldighet."
  ),
  "en": (
    "The VAT on the underlag is 25 % of the price, the Swedish rate. Check that it is foreign VAT: Swedish VAT is booked at its rate as input VAT, "
    + "not as reverse charge."
  ),
}


def _is_swedish_standard_rate(seller_vat: float, total: Any) -> bool:
  """Whether a charge is the Swedish standard rate of the price before it (half a percentage point either way). With no
  total to measure against the rate cannot be told, so it is not ruled out."""
  net = to_double(total) - seller_vat if total is not None else 0.0
  if not net > 0:
    return True
  return abs(seller_vat / net - 0.25) <= 0.005


def seller_vat_on_reverse_charge(*, seller_vat: Any, total: Any = None, seller: SellerIdentity | None = None, confirmed_foreign: bool) -> dict[str, Any]:
  """sellerVatOnReverseCharge: a reverse charge asked for on an underlag whose reading shows the seller's VAT:
  - {verdict: "no_seller_vat"};
  - {verdict: "refused", reason: "seller_vat_swedish", source}: the document names a Swedish seller, refused whatever the
    caller states (Swedish VAT on an invoice is ordinary ingående moms);
  - {verdict: "refused", reason: "not_confirmed", addressCountry}: nobody has stated the charge to be foreign;
    addressCountry when the VAT number is Swedish and the address abroad (swedish_vat_number_abroad), so the question is
    whether the seller is established in Sweden for the sale (ML 2023:200 16 kap. 4 §);
  - {verdict: "confirmed", couldBeSwedishVat}: stated foreign (FOREIGN_SELLER_VAT_FLAG). The 25 % warning is not given
    beside a Swedish number: the document says Swedish VAT itself, and the caller has answered why it is not deducted."""
  vat = to_double(seller_vat) if seller_vat is not None else 0.0
  if not vat > 0:
    return {"verdict": "no_seller_vat"}
  read = seller_country(seller)
  if read["region"] == "se":
    source: SellerCountrySource | None = read["source"]
    return {"verdict": "refused", "reason": "seller_vat_swedish", "source": source}
  address_country = swedish_vat_number_abroad(seller)
  if not confirmed_foreign:
    return {"verdict": "refused", "reason": "not_confirmed", "addressCountry": address_country}
  return {"verdict": "confirmed", "couldBeSwedishVat": address_country is None and _is_swedish_standard_rate(vat, total)}


def seller_vat_refusal_message(reason: Literal["seller_vat_swedish", "not_confirmed"], charged: str, address_country: str | None = None) -> Bilingual:
  """sellerVatRefusalMessage: the refusal's words for the two reasons; with `address_country` (a Swedish VAT number beside
  an address abroad), the question of where the seller is established."""
  if reason == "not_confirmed" and address_country:
    return {
      "sv": (
        "Omvänd skattskyldighet avvisas tills den bekräftas: säljaren har ett svenskt momsnummer men adressen på underlaget är i "
        + f"{get_country_name(address_country, 'sv')}, och säljaren har debiterat moms ({charged}). Är köpet en tjänst som beskattas i Sverige "
        + "enligt huvudregeln och säljaren inte etablerad i Sverige för försäljningen, är det köparen som redovisar momsen och momsen "
        + "på fakturan är felaktigt debiterad och dras inte av: "
        + f"skicka då igen med {FOREIGN_SELLER_VAT_FLAG}=true. Deltar säljarens etablering i Sverige i försäljningen, "
        + "bokför med momssatsen (standard_25) i stället."
      ),
      "en": (
        "Reverse charge refused until confirmed: the seller has a Swedish VAT number but the underlag's address is in "
        + f"{get_country_name(address_country, 'en')}, and the seller charged VAT ({charged}). If the purchase is a service taxed in Sweden "
        + "under the main rule and the seller is not established in Sweden for the sale, the buyer accounts for the VAT, and the VAT "
        + "on the invoice was charged in error and is not deducted: "
        + f"resend with {FOREIGN_SELLER_VAT_FLAG}=true. If the seller's establishment in Sweden takes part in the "
        + "sale, book it at its rate (standard_25) instead."
      ),
    }
  if reason == "seller_vat_swedish":
    return {
      "sv": (
        f"Omvänd skattskyldighet avvisas: underlaget visar en svensk säljare som har debiterat moms ({charged}). Det är svensk moms: "
        + f"bokför med momssatsen (till exempel standard_25), då dras den av som ingående moms. {FOREIGN_SELLER_VAT_FLAG} gäller bara utländsk moms."
      ),
      "en": (
        f"Reverse charge refused: the underlag shows a Swedish seller that charged VAT ({charged}). That is Swedish VAT: "
        + f"book it at its rate (for example standard_25) and it is deducted as input VAT. {FOREIGN_SELLER_VAT_FLAG} only covers foreign VAT."
      ),
    }
  return {
    "sv": (
      f"Omvänd skattskyldighet avvisas: underlaget visar att säljaren har debiterat moms ({charged}). Är det utländsk moms som säljaren "
      + f"debiterat felaktigt, skicka igen med {FOREIGN_SELLER_VAT_FLAG}=true: köpet bokförs då med omvänd skattskyldighet på hela det betalda "
      + "beloppet, den utländska momsen inräknad, och den momsen dras inte av. Är det svensk moms, bokför med momssatsen (standard_25) i stället."
    ),
    "en": (
      f"Reverse charge refused: the underlag shows the seller charged VAT ({charged}). If it is foreign VAT the seller charged in error, "
      + f"resend with {FOREIGN_SELLER_VAT_FLAG}=true: the purchase is then booked as reverse charge on the whole amount paid, the foreign VAT "
      + "included, and that VAT is not deducted. If it is Swedish VAT, book it at its rate (standard_25) instead."
    ),
  }
