"""Per-account momsruta for VAT accounts, klass 26 (src/lib/vat/account-vat-box.ts).

The declaration maps 26xx accounts to their ruta by BAS number (ACCOUNT_RUTA in lib/reports/vat-declaration.ts). A chart
that predates the 2015 BAS layout, or that a source system laid out differently, books the same VAT on other numbers:
Fortnox charts commonly carry EU-förvärv on 2615, import on 2616 and tjänster utanför EU on 2617, where BAS reads 2615 as
import (ruta 60), 2616 as VMB (ruta 10) and knows no 2617 at all. Renaming the accounts on import is not an option (the
numbers are the company's history), so the account itself carries the ruta it feeds.

`vat_box` on chart_of_accounts is that override: null keeps the BAS mapping, a box code routes the balance there. There is
deliberately no "no box" value: a 26xx account with a balance is VAT until proven otherwise, and an opt-out would let a
real balance leave the declaration in silence. Only 26xx accounts other than 2650 (the momsredovisning clearing account)
may carry one; the DB CHECK mirrors ACCOUNT_VAT_BOXES and is_vat_box_account.
"""

import re
from typing import Any, Literal, cast, get_args

from api.common.js_regex import js_re
from api.vat.account_vat_treatment import AccountVatRutaMapping
from api.vat.moms_box_mapping import BOX_LABELS, get_box_for_account

# Boxes a VAT account can feed: output VAT (10-12, 30-32, 60-62) or input VAT (48). The alias is the one spelling; the
# tuples (one name for the set the schema, the DB CHECK and the UI share) and the request schemas are derived from it.
type AccountVatBox = Literal["10", "11", "12", "30", "31", "32", "60", "61", "62", "48"]
ACCOUNT_VAT_BOX_CODES: tuple[AccountVatBox, ...] = get_args(AccountVatBox.__value__)
ACCOUNT_VAT_BOXES: tuple[AccountVatBox, ...] = ACCOUNT_VAT_BOX_CODES

_VAT_ACCOUNT = re.compile(r"26[0-9]{2}")


def is_account_vat_box(value: Any) -> bool:
  return isinstance(value, str) and value in ACCOUNT_VAT_BOXES


def is_vat_box_account(account_number: str) -> bool:
  """isVatBoxAccount: whether an account may carry a momsruta override, a four-digit 26xx number other than 2650. 2650 nets
  the declaration and must never feed a box; every other 26xx account is a VAT account by BAS convention."""
  return _VAT_ACCOUNT.fullmatch(account_number) is not None and account_number != "2650"


def vat_box_ruta_mapping(box: AccountVatBox) -> AccountVatRutaMapping:
  """vatBoxRutaMapping: the ruta an override routes the balance to, in the shape the declaration consumes for dynamic
  accounts. Output VAT boxes read the credit balance, ruta 48 the debit balance, the same sides the static BAS map uses,
  so a period dominated by credit notes comes out negative rather than lost."""
  return {"box": f"ruta{box}", "side": "debit" if box == "48" else "credit"}


def bas_vat_box(account_number: str) -> AccountVatBox | None:
  """basVatBox: the BAS box a VAT account feeds without an override, or None when BAS knows no such number."""
  box = get_box_for_account(account_number)
  return cast(AccountVatBox, box) if is_account_vat_box(box) else None


def vat_box_label(box: AccountVatBox) -> str:
  return BOX_LABELS[box]


_RATE_12 = js_re(r"\b12\s*%|\b12\s*procent")
_RATE_6 = js_re(r"\b6\s*%|\b6\s*procent")
_FOREIGN = js_re(r"omvänd|förvärv|\beu\b|eu-|utanför eu|utland|tredje ?land")


def _rate_digit(name: str) -> str:
  """The last digit of the box for the rate the name states: 25 % (or unstated) 0, 12 % 1, 6 % 2."""
  if _RATE_12.search(name):
    return "1"
  return "2" if _RATE_6.search(name) else "0"


def suggest_vat_box_from_name(account_name: str) -> AccountVatBox | None:
  """suggestVatBoxFromName: the box an account's NAME says it feeds, when the name is unambiguous: "import" is ruta 60-62,
  "ingående" is ruta 48, and EU-förvärv, omvänd skattskyldighet or inköp från utlandet (varor eller tjänster) is ruta
  30-32. Plain "utgående moms" is ruta 10-12. None when the name says nothing. Used to flag a deviation from the BAS
  number in the account dialog; it never sets the override by itself."""
  name = account_name.lower()
  if "moms" not in name:
    return None
  rate = _rate_digit(name)
  if "ingående" in name:
    return "48"
  if "import" in name:
    return cast(AccountVatBox, f"6{rate}")
  if _FOREIGN.search(name) or ("inköp" in name and ("tjänst" in name or "varor" in name)):
    return cast(AccountVatBox, f"3{rate}")
  if "utgående" in name:
    return cast(AccountVatBox, f"1{rate}")
  return None


def vat_box_deviation_from_name(account_number: str, account_name: str) -> AccountVatBox | None:
  """vatBoxDeviationFromName: the box the name suggests when it differs from what the BAS number gives (or when BAS gives
  nothing), the deviation the dialog points out. None when name and number agree or the name is silent."""
  if not is_vat_box_account(account_number):
    return None
  suggested = suggest_vat_box_from_name(account_name)
  if not suggested:
    return None
  return None if suggested == bas_vat_box(account_number) else suggested
