"""The BAS 2026 accounts a nedskrivning books on (ÅRL 4:5, K3 27): the 12x8 beside the asset's accumulated-depreciation
account and the 77xx by category (src/lib/bokslut/assets/impairment-accounts.ts)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from api.accounts.bas_reference import is_standard_bas_account
from api.accounts.sru_mapping import compute_sru_code


@dataclass(frozen=True)
class ImpairmentAccounts:
  # Ackumulerade nedskrivningar (12x8).
  accumulated: str
  # Nedskrivningar (77x0-77x3).
  expense: str
  # Återföring av nedskrivningar (776x-778x).
  reversal: str


# By category: the 12x8 an asset is written down on when its own accumulated account has no BAS sibling, the nedskrivning
# and its återföring. Mark has no accumulated-impairment account of its own in BAS 2026: 1118 sits in the same
# balance-sheet post (Byggnader och mark), so the balance sheet stays right.
_CATEGORY_ACCOUNTS: dict[str, ImpairmentAccounts] = {
  "immaterial": ImpairmentAccounts("1098", "7710", "7760"),
  "building": ImpairmentAccounts("1118", "7720", "7770"),
  "land": ImpairmentAccounts("1118", "7720", "7770"),
  "land_improvement": ImpairmentAccounts("1158", "7720", "7770"),
  "machinery": ImpairmentAccounts("1218", "7731", "7781"),
  "equipment": ImpairmentAccounts("1228", "7732", "7782"),
  "vehicle": ImpairmentAccounts("1228", "7732", "7782"),
  "computer": ImpairmentAccounts("1228", "7732", "7782"),
  "other_tangible": ImpairmentAccounts("1298", "7733", "7783"),
}


def impairment_accounts_for(asset: Mapping[str, Any]) -> ImpairmentAccounts:
  """The accounts a write-down of this asset books on: the BAS sibling of its accumulated-depreciation account (12x9 ->
  12x8: 1119 -> 1118, 1229 -> 1228, 1019 -> 1018), else the category's 12x8 when it sits in the same balance-sheet post,
  else the sibling as a company account: BAS 2026 has no 1128 beside 1129, and 1118 is Byggnader och mark, not
  Förbättringsutgifter på annans fastighet."""
  category = _CATEGORY_ACCOUNTS[asset["category"]]
  own: str = asset["bas_accumulated_account"]
  accumulated = category.accumulated
  if own.endswith("8"):
    accumulated = own
  elif own.endswith("9"):
    sibling = f"{own[:-1]}8"
    if is_standard_bas_account(sibling) or compute_sru_code(accumulated) != compute_sru_code(own):
      accumulated = sibling
  return ImpairmentAccounts(accumulated, category.expense, category.reversal)


def is_goodwill(asset: Mapping[str, Any]) -> bool:
  """BAS 1070-1079: goodwill, whose write-down is never reversed (ÅRL 4:5 tredje stycket)."""
  return "1070" <= asset["bas_asset_account"] <= "1079"
