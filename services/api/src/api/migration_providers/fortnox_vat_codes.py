"""Fortnox's per-account momskod (Account.VATCode) as our account VAT treatment (port of
src/lib/providers/fortnox/vat-codes.ts, ported early by import_export.api.02).

Fortnox names its codes after the momsdeklaration ruta they feed, so the translation is ruta to ruta: a code translates
only when our treatment lands THIS account on the same ruta. That is checked per account number, because we derive the
ruta from treatment plus account: IT (24) translates on 4425 and not on 4010, which we would file on ruta 23. A
mismatch answers None and the account falls back to the label suggestion.

The keys are the codes Fortnox ships by default; anything else translates to None. Deliberately absent: the codes of
moms accounts (U1-U3, I, UOS/UEU/UTFU, UI25/12/6, R1/R2), which carry no treatment, and UT (06), 3VEU/3FEU (37-38) and
BI (50), which no treatment matches.
"""

import math
from typing import Final

from api.common.js_error import js_trim
from api.vat.account_vat_treatment import AccountVatTreatment, resolve_vat_treatment_ruta

FORTNOX_VAT_CODES: Final[dict[str, tuple[AccountVatTreatment, str]]] = {
  # Ruta 05-08: momspliktig försäljning
  "MP1": ("standard_25", "ruta05"),
  "MP2": ("reduced_12", "ruta05"),
  "MP3": ("reduced_6", "ruta05"),
  "BVMB": ("vmb", "ruta07"),
  "HFS": ("rental_voluntary", "ruta08"),
  # Ruta 20-24: inköp med omvänd betalningsskyldighet
  "IVEU": ("reverse_charge_eu_goods", "ruta20"),
  "ITEU": ("reverse_charge_eu_services", "ruta21"),
  "ITGLOB": ("reverse_charge_non_eu_services", "ruta22"),
  "IV": ("reverse_charge_domestic", "ruta23"),
  "IT": ("reverse_charge_domestic", "ruta24"),
  # Ruta 35-42: försäljning undantagen från moms
  "VTEU": ("reverse_charge_eu_goods", "ruta35"),
  "E": ("export_goods", "ruta36"),
  "FTEU": ("reverse_charge_eu_services", "ruta39"),
  "ÖTEU": ("export_services", "ruta40"),
  "OTTU": ("reverse_charge_domestic", "ruta41"),
  "MF": ("exempt", "ruta42"),
}


def fortnox_vat_code_to_treatment(code: str | None, account_number: str) -> AccountVatTreatment | None:
  """One VATCode for the given account, or None when the code is unknown or we would file the account on another ruta."""
  entry = FORTNOX_VAT_CODES.get(js_trim(code).upper()) if code else None
  if entry is None:
    return None
  treatment, ruta = entry
  first = account_number[:1]
  account_class = float(first) if first.isascii() and first.isdigit() else math.nan
  lands_on = resolve_vat_treatment_ruta(treatment, account_class, account_number)
  return treatment if lands_on and lands_on["box"] == ruta else None
