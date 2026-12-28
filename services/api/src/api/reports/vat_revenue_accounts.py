"""The momsdeklaration's reading of the company's chart (port of src/lib/reports/vat-revenue-accounts.ts)."""

from collections.abc import Mapping
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_regex import js_re
from api.vat.account_vat_box import is_account_vat_box, is_vat_box_account, vat_box_ruta_mapping
from api.vat.account_vat_treatment import (
  NOT_DOMESTIC_SALE,
  AccountVatRutaMapping,
  default_rate_for_vat_treatment,
  is_account_vat_treatment,
  resolve_vat_treatment_ruta,
)
from api.vat.moms_box_mapping import ACCOUNT_TO_BOX, BOX_LABELS, MomsBox, is_declaration_vat_account

_TAXABLE_RATES = (0.25, 0.12, 0.06)
RUTA_05_EXCLUDED_ACCOUNTS = frozenset({"3211", "3212", "3220", "3913"})
_RUTA_05_STATIC_RATE_ACCOUNTS = frozenset({"3000"})
_DOMESTIC_SALES_RATE_BY_SUFFIX = {"1": 0.25, "2": 0.12, "3": 0.06}
_RC_BASIS_BOXES = ("ruta20", "ruta21", "ruta22", "ruta23", "ruta24")

_DOMESTIC_SALES_ACCOUNT = js_re(r"^30\d([123])$")
_NAMED_RATE = js_re(r"\b(25|12|6)\s*%\s*moms\b", "i")


class DynamicVatAccounts(TypedDict):
  accounts: list[str]
  mappingByAccount: dict[str, AccountVatRutaMapping]
  explicitAccounts: set[str]
  rateByAccount: dict[str, float]
  staticRateByAccount: dict[str, float]
  rcBasisRateByAccount: dict[str, float]
  unconfiguredRevenueAccounts: dict[str, str]
  """Class 3 accounts with neither momskod nor momssats, configured or inferred, by name (REVENUE_ACCOUNT_WITHOUT_RUTA)."""
  unconfiguredVatAccounts: dict[str, str]
  """VAT accounts (2610-2649) without a momsruta of the company's own, by name (VAT_ACCOUNT_WITHOUT_RUTA)."""


def infer_domestic_sales_rate(account_number: str, account_name: str) -> float | None:
  """inferDomesticSalesRate: the rate of a BAS 30x1-30x3 account whose name states the same rate, vetoed by
  NOT_DOMESTIC_SALE. The webshop bulk sweep accepts an account for a rate exactly when this counts it toward ruta 05."""
  match = _DOMESTIC_SALES_ACCOUNT.search(account_number)
  if not match or NOT_DOMESTIC_SALE.search(account_name):
    return None
  expected = _DOMESTIC_SALES_RATE_BY_SUFFIX[match[1]]
  named = {int(found[1]) / 100 for found in _NAMED_RATE.finditer(account_name)}
  return expected if named == {expected} else None


def _class_of(row: Mapping[str, Any]) -> int:
  account_class = row.get("account_class")
  return int(row["account_number"][0]) if account_class is None else account_class


def resolve_effective_vat_rate(row: Mapping[str, Any]) -> float | None:
  """resolveEffectiveVatRate: an explicit momssats wins, then the rate the configured treatment implies, and for class 3 the
  one its number and name state. The declaration's ruta 05 arithmetic and the webshop bulk sweep both read it (#1912)."""
  account_class, treatment = _class_of(row), row["default_vat_treatment"]
  if row["default_vat_rate"] is not None:
    return float(row["default_vat_rate"])
  if is_account_vat_treatment(treatment):
    return default_rate_for_vat_treatment(treatment, account_class)
  return infer_domestic_sales_rate(row["account_number"], row["account_name"]) if account_class == 3 else None


def is_unclassified_revenue_account(row: Mapping[str, Any]) -> bool:
  """isUnclassifiedRevenueAccount: a class 3 account with no momskod and no momssats, configured or inferred."""
  if _class_of(row) != 3 or is_account_vat_treatment(row["default_vat_treatment"]):
    return False
  return resolve_effective_vat_rate(row) is None


def resolve_revenue_vat_box(row: Mapping[str, Any]) -> MomsBox | None:
  """resolveRevenueVatBox: the box of a class 3 account: its treatment's (None for OSS), else the static BAS one."""
  treatment = row["default_vat_treatment"]
  if is_account_vat_treatment(treatment):
    mapping = resolve_vat_treatment_ruta(treatment, _class_of(row), row["account_number"])
    code: Any = mapping["box"].removeprefix("ruta") if mapping else None
    return code if code in BOX_LABELS else None
  return ACCOUNT_TO_BOX.get(row["account_number"])


def resolve_revenue_declaration_box(row: Mapping[str, Any]) -> MomsBox | None:
  """resolveRevenueDeclarationBox: the box a class 3 account's sales land in the way fetch_dynamic_vat_accounts reaches it, so
  also ruta 05 for an account that resolves to a taxable Swedish rate. None when the declaration does not read it."""
  if is_account_vat_treatment(row["default_vat_treatment"]):
    return resolve_revenue_vat_box(row)
  if static_box := ACCOUNT_TO_BOX.get(row["account_number"]):
    return static_box
  if row["account_number"] in RUTA_05_EXCLUDED_ACCOUNTS:
    return None
  return "05" if resolve_effective_vat_rate(row) in _TAXABLE_RATES else None


async def fetch_dynamic_vat_accounts(session: AsyncSession, company_id: UUID | str) -> DynamicVatAccounts:
  """fetchDynamicVatAccounts: how the company's own accounts change the fixed BAS map; explicit account treatments win,
  accounts without one keep the BAS fallback."""
  rows = await session.execute(
    text("""
      SELECT account_number, account_name, account_class, default_vat_rate, default_vat_treatment, vat_box
      FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_class IN (2, 3, 4, 5, 6) ORDER BY account_number
    """),
    {"c": str(company_id)},
  )
  return classify_vat_accounts([dict(row) for row in rows.mappings()])


def classify_vat_accounts(rows: list[dict[str, Any]]) -> DynamicVatAccounts:
  result: DynamicVatAccounts = {
    "accounts": [],
    "mappingByAccount": {},
    "explicitAccounts": set(),
    "rateByAccount": {},
    "staticRateByAccount": {},
    "rcBasisRateByAccount": {},
    "unconfiguredRevenueAccounts": {},
    "unconfiguredVatAccounts": {},
  }
  for row in rows:
    if row["account_class"] == 2:
      _classify_balance_account(result, row)
    elif is_account_vat_treatment(row["default_vat_treatment"]):
      _classify_treated_account(result, row)
    elif row["account_class"] == 3:
      _classify_revenue_account(result, row)
  return result


def _classify_balance_account(result: DynamicVatAccounts, row: Mapping[str, Any]) -> None:
  """A VAT account with a momsruta of its own leaves its BAS box for the chosen one."""
  account = row["account_number"]
  if not is_vat_box_account(account):
    return
  if not is_account_vat_box(row["vat_box"]):
    if is_declaration_vat_account(account):
      result["unconfiguredVatAccounts"][account] = row["account_name"]
    return
  result["explicitAccounts"].add(account)
  result["mappingByAccount"][account] = vat_box_ruta_mapping(row["vat_box"])
  result["accounts"].append(account)


def _classify_treated_account(result: DynamicVatAccounts, row: Mapping[str, Any]) -> None:
  account = row["account_number"]
  result["explicitAccounts"].add(account)
  mapping = resolve_vat_treatment_ruta(row["default_vat_treatment"], row["account_class"], account)
  if mapping is None:
    return
  result["mappingByAccount"][account] = mapping
  # Static BAS accounts too: the measured accounts are a set, and some exist only in the separate moms-box mirror.
  result["accounts"].append(account)
  rate = resolve_effective_vat_rate(row)
  if rate is None or rate not in _TAXABLE_RATES:
    return
  if mapping["box"] == "ruta05":
    result["staticRateByAccount" if account in ACCOUNT_TO_BOX else "rateByAccount"][account] = rate
  elif mapping["box"] in _RC_BASIS_BOXES:
    result["rcBasisRateByAccount"][account] = rate


def _classify_revenue_account(result: DynamicVatAccounts, row: Mapping[str, Any]) -> None:
  account = row["account_number"]
  rate = resolve_effective_vat_rate(row)
  if rate is None:
    result["unconfiguredRevenueAccounts"][account] = row["account_name"]
  elif rate not in _TAXABLE_RATES:
    return
  elif account in ACCOUNT_TO_BOX:
    if account in _RUTA_05_STATIC_RATE_ACCOUNTS:
      result["staticRateByAccount"][account] = rate
  elif account not in RUTA_05_EXCLUDED_ACCOUNTS:
    result["accounts"].append(account)
    result["mappingByAccount"][account] = {"box": "ruta05", "side": "credit"}
    result["rateByAccount"][account] = rate
