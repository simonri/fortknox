"""lib/bookkeeping/__tests__/template-groups.test.ts and template-source-type.test.ts: the template families, the
machine category derived from a template's lines, and the source_type a category books under."""

import re
from typing import Any

from api.bookkeeping.template_groups import GROUP_LABEL_KEYS, GROUP_ORDER, derive_library_category, group_for_account, library_template_group
from api.bookkeeping.template_source_type import source_type_for_template_category


def line(account: str, type_: str = "business", side: str = "debit") -> dict[str, Any]:
  return {"account": account, "label": account, "side": side, "type": type_, "ratio": 1}


# template-groups.test.ts


def test_group_order_lists_every_family_of_the_catalog_exactly_once_with_a_label_key() -> None:
  # GROUP_LABEL_KEYS is keyed by TemplateGroup, so its keys are every family the type knows.
  catalog = sorted(GROUP_LABEL_KEYS)
  assert sorted(GROUP_ORDER) == catalog
  assert len(set(GROUP_ORDER)) == len(GROUP_ORDER)
  for g in GROUP_ORDER:
    assert re.match(r"^group_", GROUP_LABEL_KEYS[g])


def test_group_for_account_files_accounts_where_the_static_catalog_files_them() -> None:
  expected = {
    "5010": "premises",
    "5420": "it_software",
    "5410": "office_supplies",
    "5611": "vehicle",
    "5810": "travel",
    "5910": "marketing",
    "6071": "representation",
    "6310": "insurance",
    "6530": "professional_services",
    "6570": "bank_finance",
    "6212": "telecom",
    "7010": "personnel",
    "3001": "revenue",
    "4515": "goods",
    "8410": "bank_finance",
    "8910": "closing",
    "1630": "tax",
    "2650": "tax",
    "2018": "private_transfers",
    "1220": "equipment",
  }
  for account, group in expected.items():
    assert group_for_account(account) == group, account
  assert group_for_account("19") is None
  assert group_for_account(None) is None


def test_library_template_group_lets_the_category_decide_for_the_families_an_account_cannot() -> None:
  assert library_template_group({"category": "vat", "lines": [line("2611"), line("2641"), line("2650")]}) == "tax"
  assert library_template_group({"category": "tax_account", "lines": [line("2731"), line("1630", "settlement", "credit")]}) == "tax"
  assert library_template_group({"category": "year_end", "lines": [line("8811"), line("2110", "business", "credit")]}) == "closing"
  assert library_template_group({"category": "private_transfer", "lines": [line("2013"), line("1930", "settlement", "credit")]}) == "private_transfers"
  assert library_template_group({"category": "salary", "lines": [line("7010"), line("1930", "settlement", "credit")]}) == "personnel"


def test_library_template_group_files_the_rest_by_the_business_account() -> None:
  assert library_template_group({"category": "other", "lines": [line("1930", "settlement", "credit"), line("5420")]}) == "it_software"
  eu_purchase = [line("4535"), line("2614", "vat", "credit"), line("2645", "vat"), line("1930", "settlement", "credit")]
  assert library_template_group({"category": "eu_trade", "lines": eu_purchase}) == "goods"
  assert library_template_group({"category": "eu_trade", "lines": [line("1510", "settlement"), line("3308", "business", "credit")]}) == "revenue"
  assert library_template_group({"category": "financial", "lines": [line("8410"), line("1930", "settlement", "credit")]}) == "bank_finance"
  assert library_template_group({"category": "financial", "lines": []}) == "bank_finance"
  assert library_template_group({"category": "other", "lines": []}) == "financial"


def test_derive_library_category_keeps_the_vat_category_for_a_vat_netting() -> None:
  assert derive_library_category([line("2611"), line("2641", "business", "credit"), line("2650", "business", "credit")]) == "vat"


def test_derive_library_category_recognises_the_other_historical_filings_from_the_accounts() -> None:
  assert derive_library_category([line("4535"), line("2614", "vat", "credit"), line("2645", "vat"), line("1930", "settlement", "credit")]) == "eu_trade"
  assert derive_library_category([line("2731"), line("1630", "settlement", "credit")]) == "tax_account"
  assert derive_library_category([line("2013"), line("1930", "settlement", "credit")]) == "private_transfer"
  assert derive_library_category([line("7010"), line("2710", "business", "credit"), line("1930", "settlement", "credit")]) == "salary"
  assert derive_library_category([line("6072"), line("2641", "vat"), line("1930", "settlement", "credit")]) == "representation"
  assert derive_library_category([line("8811"), line("2110", "business", "credit")]) == "year_end"
  assert derive_library_category([line("8410"), line("1930", "settlement", "credit")]) == "financial"
  assert derive_library_category([line("5420"), line("2641", "vat"), line("1930", "settlement", "credit")]) == "other"
  assert derive_library_category([]) == "other"


# template-source-type.test.ts


def test_source_type_routes_the_vat_category_to_vat_settlement() -> None:
  assert source_type_for_template_category("vat") == "vat_settlement"


def test_source_type_is_undefined_for_categories_without_a_dedicated_source_type() -> None:
  for category in ("eu_trade", "tax_account", "private_transfer", "salary", "representation", "year_end", "financial", "other"):
    assert source_type_for_template_category(category) is None  # type: ignore[arg-type]


def test_source_type_is_undefined_for_null_and_undefined() -> None:
  assert source_type_for_template_category(None) is None
