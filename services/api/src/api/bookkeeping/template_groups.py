"""Template families (port of lib/bookkeeping/template-groups.ts).

One vocabulary for every place a person picks how something books: the families of the static catalog
(booking_templates). Library templates, system and own alike, are filed into the same families here, so every
picker says the same words. The stored `category` column stays the machine field it always was (the vat category
routes an entry into the momsredovisning series); it is derived from the lines on save and never shown.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from api.bookkeeping.booking_template_schemas import BookingTemplateCategory
from api.bookkeeping.booking_templates import TemplateGroup
from api.bookkeeping.vat_entries import is_reverse_charge_vat_account
from api.common.invariants.account_number import is_account_number
from api.common.zod import js_trim

GROUP_ORDER: list[TemplateGroup] = [
  "premises",
  "vehicle",
  "it_software",
  "office_supplies",
  "goods",
  "marketing",
  "travel",
  "representation",
  "insurance",
  "professional_services",
  "bank_finance",
  "telecom",
  "education",
  "personnel",
  "revenue",
  "financial",
  "tax",
  "closing",
  "private_transfers",
  "equipment",
]

GROUP_LABEL_KEYS: dict[TemplateGroup, str] = {
  "premises": "group_premises",
  "vehicle": "group_vehicle",
  "it_software": "group_it_software",
  "office_supplies": "group_office_supplies",
  "goods": "group_goods",
  "marketing": "group_marketing",
  "travel": "group_travel",
  "representation": "group_representation",
  "insurance": "group_insurance",
  "professional_services": "group_professional_services",
  "bank_finance": "group_bank_finance",
  "telecom": "group_telecom",
  "education": "group_education",
  "personnel": "group_personnel",
  "revenue": "group_revenue",
  "financial": "group_financial",
  "tax": "group_tax",
  "closing": "group_closing",
  "private_transfers": "group_private_transfers",
  "equipment": "group_equipment",
}
"""i18n keys in the `tx_template_picker` namespace."""

_PRIVATE_ACCOUNTS = frozenset({"2010", "2011", "2012", "2013", "2017", "2018", "2019", "2893", "2898"})

# Account ranges of classes 5 and 6, checked in the TS's order after the 5000-5399 and 5420/5421 arms.
_RANGES: list[tuple[int, int, TemplateGroup]] = [
  (5400, 5499, "office_supplies"),
  (5500, 5599, "equipment"),
  (5600, 5699, "vehicle"),
  (5700, 5899, "travel"),
  (5900, 5999, "marketing"),
  (6000, 6069, "marketing"),
  (6070, 6079, "representation"),
  (6080, 6199, "office_supplies"),
  (6200, 6299, "telecom"),
  (6300, 6399, "insurance"),
  (6400, 6499, "professional_services"),
  (6500, 6569, "professional_services"),
  (6570, 6579, "bank_finance"),
  (6580, 6599, "professional_services"),
  (6600, 6899, "office_supplies"),
  (6900, 6999, "bank_finance"),
]

_FIRST_BUSINESS_RE = re.compile(r"^[3-8]")
_EU_REVENUE_RE = re.compile(r"^33[0-9][0-9]$")
_REPRESENTATION_RE = re.compile(r"^607[0-9]$")
_YEAR_END_RE = re.compile(r"^88[0-9][0-9]$|^89[0-9][0-9]$|^21[0-9][0-9]$")


def group_for_account(account: str | None) -> TemplateGroup | None:
  """The family of a BAS account, following where the static catalog files the same accounts. Ranges, not single
  numbers, so a company's own sub-accounts land beside their siblings."""
  a = js_trim(account or "")
  if not is_account_number(a):
    return None
  n = int(a)
  if a in ("1630", "2650") or a.startswith(("25", "27")):
    return "tax"
  if a in _PRIVATE_ACCOUNTS:
    return "private_transfers"
  if a.startswith("12"):
    return "equipment"
  if a.startswith(("1", "2")):
    return "financial"
  if a.startswith("3"):
    return "revenue"
  if a.startswith("4"):
    return "goods"
  if 5000 <= n <= 5399:
    return "premises"
  if a in ("5420", "5421"):
    return "it_software"
  for low, high, group in _RANGES:
    if low <= n <= high:
      return group
  if a.startswith("7"):
    return "personnel"
  if 8800 <= n <= 8999:
    return "closing"
  if a.startswith("84"):
    return "bank_finance"
  if a.startswith("8"):
    return "financial"
  return None


def library_template_group(t: Mapping[str, Any]) -> TemplateGroup:
  """The family a library template ({category, lines}) belongs to. The stored category decides for the families the
  account alone cannot (a VAT netting, a year-end posting, an owner's transaction); everything else follows the first
  business line's account, then the first line's."""
  category = t.get("category")
  if category in ("vat", "tax_account"):
    return "tax"
  if category == "year_end":
    return "closing"
  if category == "private_transfer":
    return "private_transfers"
  if category == "salary":
    return "personnel"
  if category == "representation":
    return "representation"
  raw = t.get("lines")
  lines: Sequence[Mapping[str, Any]] = raw if isinstance(raw, list) else []
  business = (
    next((line for line in lines if line.get("type") == "business" and _FIRST_BUSINESS_RE.search(line.get("account") or "")), None)
    or next((line for line in lines if line.get("type") == "business"), None)
    or next((line for line in lines if line.get("type") != "vat"), None)
    or (lines[0] if lines else None)
  )
  return group_for_account(business.get("account") if business else None) or ("bank_finance" if category == "financial" else "financial")


def derive_library_category(lines: Sequence[Mapping[str, Any]] | Any) -> BookingTemplateCategory:
  """The machine category for a set of template lines. Only `vat` carries behaviour (entries route into the
  momsredovisning series); the rest keep the historical filing so existing rows and their group stay stable."""
  rows: Sequence[Mapping[str, Any]] = lines if isinstance(lines, list) else []
  accounts = [a for a in (js_trim(line.get("account") or "") for line in rows) if is_account_number(a)]
  if not accounts:
    return "other"
  non_vat = [a for a in accounts if not a.startswith("26")]
  if "2650" in accounts and not non_vat:
    return "vat"
  if any(is_reverse_charge_vat_account(a) for a in accounts) or any(_EU_REVENUE_RE.search(a) for a in accounts):
    return "eu_trade"
  if "1630" in accounts:
    return "tax_account"
  if any(a in _PRIVATE_ACCOUNTS for a in accounts):
    return "private_transfer"
  if any(a.startswith("7") for a in accounts) and any(a.startswith("27") for a in accounts):
    return "salary"
  if any(_REPRESENTATION_RE.search(a) for a in accounts):
    return "representation"
  if any(_YEAR_END_RE.search(a) for a in accounts):
    return "year_end"
  if any(a.startswith("8") for a in accounts):
    return "financial"
  return "other"
