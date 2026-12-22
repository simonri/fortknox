"""The momsdeklaration ruta a revenue account reports in (src/lib/vat/moms-box-mapping.ts).

Stub (PLAN 4.10), needed by bookkeeping.delta.08 (test_category_revenue_account's ruta cases); vat.api.01 ports it.

Owner-module values (RULINGS 1), copied verbatim by bookkeeping.delta.19 for the counterparty templates' moms reading
and reverse-charge replay (stubs/bookkeeping.csv): the basis rows of VAT_ACCOUNT_TABLE (BASIS_ACCOUNTS),
reverseChargeBasisAccounts, importBasisAccounts and bookingVatRole. vat.api.01 replaces them with the port.
"""

import re
from typing import Literal

from api.common.port_stub import PortStub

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


def get_box_for_account(account: str) -> str | None:
  raise PortStub("src/lib/vat/moms-box-mapping.ts:getBoxForAccount")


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
