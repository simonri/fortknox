"""INK2 1.4 (SRU 7132) and 1.5 (7133): the underlag för särskild löneskatt på pensionskostnader. Port of
src/lib/reports/ink2/sarskild-loneskatt-underlag.ts, ported early by tax.api.01.

An aktiebolag pays the tax through its inkomstdeklaration (Skatteverket, "Särskild löneskatt": the underlag goes on the first
page of Inkomstdeklaration 2 and the tax is charged on the slutskattebesked), so a missing 1.4 is a tax nobody charges.

The underlag is the base the bokslut books the tax on: the year's net on the pension premium accounts 7410-7419
(is_slp_pension_account, shared with the supplier-invoice SLP lines and the year-end calculator). Two checks say when the
books and the declaration may not agree:

- The SLP booked on 7533 is not 24,26 % of that base: either the tax is not booked yet, or it was booked on a base the
  declaration does not see (a pension provision booked straight to 2210, say).
- Other pension cost accounts (742x-749x: pension payments, changes in a pension provision) carry a balance. Some of them
  belong in the underlag (lagen 1991:687), and the ledger alone cannot say which.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.bookkeeping.slp_lines import SLP_RATE, is_slp_pension_account
from api.money import round_ore, sum_ore, to_double
from api.tax.ink2.balances import HALF_ORE, closing_net_debit, whole_kronor

# 2 kr: the base is filed in whole kronor and the tax is booked in öre or whole kronor.
_BOOKED_SLP_TOLERANCE_KR = 2


@dataclass(frozen=True, slots=True)
class SarskildLoneskattUnderlag:
  # 1.4, whole kronor, 0 when the base is not positive.
  underlag: int
  # 1.5, whole kronor: a negative base, positive here.
  negativt_underlag: int
  # The SLP booked on 7533 for the year, to the öre.
  booked_slp: Decimal
  warnings: list[str]


def compute_sarskild_loneskatt_underlag(income_statement_rows: Sequence[Mapping[str, Any]]) -> SarskildLoneskattUnderlag:
  base = sum_ore([closing_net_debit(row) for row in income_statement_rows if is_slp_pension_account(row["account_number"])])
  booked_slp = sum_ore([closing_net_debit(row) for row in income_statement_rows if row["account_number"] == "7533"])
  other_pension_accounts = [
    row["account_number"]
    for row in income_statement_rows
    if re.fullmatch(r"74[0-9]{2}", row["account_number"]) and not is_slp_pension_account(row["account_number"]) and abs(closing_net_debit(row)) >= HALF_ORE
  ]

  warnings: list[str] = []
  underlag = whole_kronor(base) if base > 0 else 0
  negativt_underlag = whole_kronor(-base) if base < 0 else 0

  expected_slp = round_ore(max(0.0, to_double(base)) * SLP_RATE)
  if abs(booked_slp - expected_slp) > _BOOKED_SLP_TOLERANCE_KR:
    warnings.append(
      f"Bokförd särskild löneskatt på konto 7533 är {whole_kronor(booked_slp)} kr, men 24,26 % av pensionskostnaderna på konto 7410-7419 "
      + f"({underlag} kr, punkt 1.4) är {whole_kronor(expected_slp)} kr. Kontrollera att bokslutet har bokat skatten och att underlaget i "
      + "punkt 1.4 tar med samma pensionskostnader."
    )
  if other_pension_accounts:
    warnings.append(
      f"Konto {', '.join(other_pension_accounts)} har pensionskostnader som inte ingår i underlaget i punkt 1.4. Utbetalda pensioner och "
      + "ökningar av pensionsavsättningar ska ofta ingå i underlaget för särskild löneskatt: kontrollera och justera punkt 1.4 i "
      + "Skatteverkets e-tjänst."
    )
  return SarskildLoneskattUnderlag(underlag, negativt_underlag, booked_slp, warnings)
