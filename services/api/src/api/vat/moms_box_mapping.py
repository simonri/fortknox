"""The momsdeklaration ruta an account reports in (src/lib/vat/moms-box-mapping.ts). vat.api.01 ports it.

getBoxForAccount and the accounts it answers for are an owner-module value (RULINGS 1), copied by bookkeeping.api.16:
the voucher warnings guard (checkVoucherPlausibility) asks it on every typed booking.

Owner-module values (RULINGS 1), copied verbatim by bookkeeping.delta.19 for the counterparty templates' moms reading
and reverse-charge replay (stubs/bookkeeping.csv): the basis rows of VAT_ACCOUNT_TABLE (BASIS_ACCOUNTS),
reverseChargeBasisAccounts, importBasisAccounts and bookingVatRole. vat.api.01 replaces them with the port.
"""

import re
from typing import Literal

type VatBasisKind = Literal["eu_goods", "eu_services", "non_eu_services", "domestic_goods", "domestic_services", "import"]
type BookingVatRole = Literal["reverse_charge", "standard_25", "reduced_12", "reduced_6", "input", "other_vat", "not_vat"]

# The basis rows of VAT_ACCOUNT_TABLE in Object.entries order: its keys are integer-like, so ascending by account.
# (account, kind, rate).
BASIS_ACCOUNTS: tuple[tuple[str, VatBasisKind, float], ...] = (
  ("4415", "domestic_goods", 0.25),
  ("4416", "domestic_goods", 0.12),
  ("4417", "domestic_goods", 0.06),
  ("4425", "domestic_services", 0.25),
  ("4426", "domestic_services", 0.12),
  ("4427", "domestic_services", 0.06),
  ("4515", "eu_goods", 0.25),
  ("4516", "eu_goods", 0.12),
  ("4517", "eu_goods", 0.06),
  ("4531", "non_eu_services", 0.25),
  ("4532", "non_eu_services", 0.12),
  ("4533", "non_eu_services", 0.06),
  ("4535", "eu_services", 0.25),
  ("4536", "eu_services", 0.12),
  ("4537", "eu_services", 0.06),
  ("4545", "import", 0.25),
  ("4546", "import", 0.12),
  ("4547", "import", 0.06),
)


# VAT_ACCOUNT_TABLE's accounts by box (ACCOUNT_TO_BOX the other way round), its label-only ones (3109, 3521, 3522) too.
_ACCOUNTS_BY_BOX: dict[str, tuple[str, ...]] = {
  "05": ("3000", "3001", "3002", "3003"),
  "06": ("3401", "3402", "3403"),
  "08": ("3913",),
  "10": ("2610", "2611", "2612", "2613", "2616"),
  "11": ("2620", "2621", "2622", "2623", "2626"),
  "12": ("2630", "2631", "2632", "2633", "2636"),
  "20": ("4515", "4516", "4517"),
  "21": ("4535", "4536", "4537"),
  "22": ("4531", "4532", "4533"),
  "23": ("4415", "4416", "4417"),
  "24": ("4425", "4426", "4427"),
  "30": ("2614",),
  "31": ("2624",),
  "32": ("2634",),
  "35": ("3108", "3521"),
  "36": ("3105", "3522"),
  "37": ("4512",),
  "38": ("3107", "3109"),
  "39": ("3308",),
  "40": ("3305",),
  "41": ("3231", "3232", "3233"),
  "42": ("3004", "3100", "3404", "3980", "3994"),
  "48": ("2640", "2641", "2642", "2645", "2646", "2647", "2649"),
  "50": ("4545", "4546", "4547"),
  "60": ("2615",),
  "61": ("2625",),
  "62": ("2635",),
}
_BOX_BY_ACCOUNT: dict[str, str] = {account: box for box, accounts in _ACCOUNTS_BY_BOX.items() for account in accounts}


# BOX_LABELS: the momsdeklaration label per box.
BOX_LABELS: dict[str, str] = {
  "05": "Momspliktig försäljning",
  "06": "Momspliktiga uttag",
  "07": "Vinstmarginalbeskattning",
  "08": "Hyresinkomster (frivillig beskattning)",
  "10": "Utgående moms 25%",
  "11": "Utgående moms 12%",
  "12": "Utgående moms 6%",
  "20": "Inköp varor från EU",
  "21": "Inköp tjänster från EU",
  "22": "Inköp tjänster utanför EU",
  "23": "Inköp varor Sverige (omvänd skattskyldighet)",
  "24": "Inköp tjänster Sverige (omvänd skattskyldighet)",
  "30": "Utgående moms på inköp 25%",
  "31": "Utgående moms på inköp 12%",
  "32": "Utgående moms på inköp 6%",
  "35": "Varuförsäljning till annat EU-land",
  "36": "Varuförsäljning utanför EU (export)",
  "37": "Mellanmans inköp vid trepartshandel",
  "38": "Mellanmans försäljning vid trepartshandel",
  "39": "Tjänsteförsäljning till EU (huvudregeln)",
  "40": "Övrig försäljning av tjänster utomlands",
  "41": "Försäljning med omvänd skattskyldighet (Sverige)",
  "42": "Övrig försäljning m.m.",
  "48": "Ingående moms att dra av",
  "49": "Moms att betala eller få tillbaka",
  "50": "Beskattningsunderlag vid import",
  "60": "Importmoms 25%",
  "61": "Importmoms 12%",
  "62": "Importmoms 6%",
}


def get_box_for_account(account: str) -> str | None:
  """getBoxForAccount: the momsdeklaration box ("10", "48", ...) the account reports in by its number; None for any other."""
  return _BOX_BY_ACCOUNT.get(account)


def reverse_charge_basis_accounts(rate: float | None = None) -> list[str]:
  """reverseChargeBasisAccounts: the reverse-charge basis accounts (rutor 20-24), optionally at one sats; import
  (4545-4547, ruta 50) is import VAT, not reverse charge."""
  return [account for account, kind, r in BASIS_ACCOUNTS if kind != "import" and (rate is None or r == rate)]


def import_basis_accounts() -> list[str]:
  """importBasisAccounts: the import basis accounts (4545-4547, ruta 50)."""
  return [account for account, kind, _ in BASIS_ACCOUNTS if kind == "import"]


def vat_basis_account(kind: VatBasisKind, rate: float) -> str | None:
  """vatBasisAccount: the basis account for a purchase type at a sats (EU goods at 12 % is 4516); None for any other
  sats. An owner-module value like the rest, copied by bookkeeping.delta.23."""
  return next((account for account, k, r in BASIS_ACCOUNTS if k == kind and r == rate), None)


_BOOKING_REVERSE_CHARGE_ACCOUNTS = frozenset({"2614", "2615", "2624", "2625", "2634", "2635", "2645", "2647"})
_ASCII_DIGIT = "[0-9]"


def booking_vat_role(account_number: str) -> BookingVatRole:
  """bookingVatRole: what a line on this account says about a booking's VAT (reverse charge or import, utgående moms
  per rate, other ingående moms, another 26xx account, or no VAT account)."""
  if account_number in _BOOKING_REVERSE_CHARGE_ACCOUNTS:
    return "reverse_charge"
  if re.fullmatch(f"261{_ASCII_DIGIT}", account_number):
    return "standard_25"
  if re.fullmatch(f"262{_ASCII_DIGIT}", account_number):
    return "reduced_12"
  if re.fullmatch(f"263{_ASCII_DIGIT}", account_number):
    return "reduced_6"
  if re.fullmatch(f"264{_ASCII_DIGIT}", account_number):
    return "input"
  if account_number.startswith("26"):
    return "other_vat"
  return "not_vat"
