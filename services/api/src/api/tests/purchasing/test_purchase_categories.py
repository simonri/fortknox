"""Port of src/lib/categories/__tests__/purchase-categories.test.ts (22 cases): the taxonomy, its display names and the
Swedish pack's accounts. One Python-only case holds the names the API serves to the web's messages."""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from api.accounts.bas_data import BAS_REFERENCE
from api.accounts.bas_data.purchase_category_accounts import SE_PURCHASE_CATEGORY_ACCOUNTS, SE_PURCHASE_CATEGORY_PACK, se_purchase_categories_for_account
from api.bookkeeping.posting_categories import BUSINESS_EVENT_CATEGORIES
from api.supplier_invoices.purchase_categories import (
  PURCHASE_CATEGORIES,
  PURCHASE_CATEGORY_CODES,
  PURCHASE_CATEGORY_GROUPS,
  PURCHASE_CATEGORY_I18N_NAMESPACE,
  PURCHASE_CATEGORY_VERSION,
  get_purchase_category,
  is_purchase_category_code,
  port_category_for,
  purchase_category_group_name_key,
  purchase_category_name_key,
)
from api.supplier_invoices.purchase_category_names import load_purchase_category_names

# The codes of pc-2026-10, pinned. Codes are permanent: a business event stores the finest key it knows, so a renamed or
# removed code orphans every event that carries it. Add codes (and bump the version), never take one away.
PC_2026_10 = (
  "expense.software.saas",
  "expense.software.licence",
  "expense.software.cloud_hosting",
  "expense.software.domains",
  "expense.software.services",
  "expense.telecom.mobile",
  "expense.telecom.landline",
  "expense.telecom.internet",
  "expense.office.supplies",
  "expense.office.printing",
  "expense.office.postage",
  "expense.premises.rent",
  "expense.premises.electricity",
  "expense.premises.heating",
  "expense.premises.water",
  "expense.premises.cleaning",
  "expense.premises.repairs",
  "expense.premises.alarm",
  "expense.equipment.hardware",
  "expense.equipment.furniture",
  "expense.equipment.tools",
  "expense.equipment.machinery",
  "expense.equipment.rental",
  "expense.equipment.repairs",
  "expense.consumables.operating_supplies",
  "expense.vehicle.fuel",
  "expense.vehicle.parking",
  "expense.vehicle.repairs",
  "expense.vehicle.leasing",
  "expense.vehicle.insurance_tax",
  "expense.vehicle.congestion_tax",
  "expense.vehicle.accessories",
  "expense.travel.flight",
  "expense.travel.train",
  "expense.travel.taxi",
  "expense.travel.hotel",
  "expense.travel.car_rental",
  "expense.travel.meals",
  "expense.travel.other",
  "expense.representation.client",
  "expense.representation.staff",
  "expense.marketing.ads",
  "expense.marketing.print",
  "expense.marketing.events",
  "expense.marketing.gifts",
  "expense.marketing.sponsorship",
  "expense.marketing.agency",
  "expense.professional_services.accounting",
  "expense.professional_services.audit",
  "expense.professional_services.legal",
  "expense.professional_services.tax_advice",
  "expense.professional_services.consulting",
  "expense.professional_services.technical",
  "expense.professional_services.staffing",
  "expense.goods.resale",
  "expense.goods.materials",
  "expense.goods.subcontracting",
  "expense.goods.packaging",
  "expense.goods.freight",
  "expense.goods.customs",
  "expense.personnel.health",
  "expense.personnel.wellness",
  "expense.personnel.recruitment",
  "expense.personnel.workwear",
  "expense.personnel.gifts",
  "expense.personnel.refreshments",
  "expense.education.training",
  "expense.education.literature",
  "expense.insurance.business",
  "expense.insurance.credit",
  "expense.insurance.deductible",
  "expense.bank_fees.fees",
  "expense.bank_fees.factoring",
  "expense.card_fees.payment_fees",
  "expense.fees.authorities",
  "expense.fees.memberships",
  "expense.fees.collection",
  "expense.fees.royalties",
  "expense.fees.patents_trademarks",
)

# The shape business_events_category_check enforces: a code stored as an event's category must pass it.
BUSINESS_EVENT_CATEGORY_SHAPE = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*")

MESSAGES = Path(__file__).resolve().parents[6] / "apps" / "web" / "src" / "messages"


def names_in_messages(locale: str) -> dict[str, Any]:
  return json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf-8"))[PURCHASE_CATEGORY_I18N_NAMESPACE]


def leaf_keys(node: Any, prefix: str = "") -> list[str]:
  """Every dotted path to a string in a nested name table."""
  if isinstance(node, str):
    return [prefix]
  if not isinstance(node, dict):
    return []
  return [leaf for key, child in node.items() for leaf in leaf_keys(child, f"{prefix}.{key}" if prefix else key)]


def name_at(table: Any, key: str) -> Any:
  """The string at a dotted key, as next-intl resolves it."""
  for segment in key.split("."):
    table = table.get(segment) if isinstance(table, dict) else None
  return table


class TestTaxonomy:
  def test_is_versioned(self) -> None:
    assert re.fullmatch(r"pc-\d{4}-\d{2}", PURCHASE_CATEGORY_VERSION)

  def test_has_unique_codes_in_the_stable_port_key_item_format(self) -> None:
    assert len(set(PURCHASE_CATEGORY_CODES)) == len(PURCHASE_CATEGORY_CODES)
    for code in PURCHASE_CATEGORY_CODES:
      assert re.fullmatch(r"[a-z]+\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*", code), code
      # Stored as a business event's category: the database's shape and length.
      assert BUSINESS_EVENT_CATEGORY_SHAPE.fullmatch(code), code
      assert len(code) <= 64

  def test_never_drops_or_renames_a_pinned_code_and_grows_only_with_a_new_version(self) -> None:
    assert set(PC_2026_10) <= set(PURCHASE_CATEGORY_CODES)
    if len(PURCHASE_CATEGORY_CODES) != len(PC_2026_10):
      assert PURCHASE_CATEGORY_VERSION != "pc-2026-10"

  def test_files_every_category_under_a_known_group_and_every_group_has_categories(self) -> None:
    for category in PURCHASE_CATEGORIES:
      assert category.group in PURCHASE_CATEGORY_GROUPS
      assert category.code.startswith(f"{category.group}.")
      assert category.name_key == f"categories.{category.code}"
    assert {c.group for c in PURCHASE_CATEGORIES} == set(PURCHASE_CATEGORY_GROUPS)

  def test_lists_categories_group_by_group_in_group_order(self) -> None:
    order = [PURCHASE_CATEGORY_GROUPS.index(c.group) for c in PURCHASE_CATEGORIES]
    assert sorted(order) == order

  def test_stays_a_small_taxonomy_about_15_groups_and_about_80_categories(self) -> None:
    assert 12 <= len(PURCHASE_CATEGORY_GROUPS) <= 20
    assert 60 <= len(PURCHASE_CATEGORY_CODES) <= 100

  def test_recognises_its_own_codes_and_nothing_else(self) -> None:
    assert is_purchase_category_code("expense.software.saas") is True
    assert is_purchase_category_code("expense.software") is False
    assert is_purchase_category_code("software.saas") is False
    assert is_purchase_category_code("Expense.Software.SaaS") is False
    assert is_purchase_category_code(42) is False
    found = get_purchase_category("expense.representation.client")
    assert found is not None and found.group == "expense.representation"
    assert get_purchase_category("nope") is None


class TestPortCategoryFor:
  def test_gives_every_code_exactly_one_parent_its_first_two_segments(self) -> None:
    for code in PURCHASE_CATEGORY_CODES:
      top, key, item = code.split(".")
      assert port_category_for(code) == f"{top}.{key}"
      assert f"{port_category_for(code)}.{item}" == code
      assert [g for g in PURCHASE_CATEGORY_GROUPS if code.startswith(f"{g}.")] == [port_category_for(code)]

  def test_is_the_group_the_category_is_listed_under(self) -> None:
    for category in PURCHASE_CATEGORIES:
      assert port_category_for(category.code) == category.group

  def test_names_parents_in_the_port_key_shape_never_a_code_of_its_own(self) -> None:
    for group in PURCHASE_CATEGORY_GROUPS:
      assert re.fullmatch(r"[a-z]+\.[a-z][a-z0-9_]*", group), group
      assert BUSINESS_EVENT_CATEGORY_SHAPE.fullmatch(group), group
      assert is_purchase_category_code(group) is False
    assert len(set(PURCHASE_CATEGORY_GROUPS)) == len(PURCHASE_CATEGORY_GROUPS)

  def test_keeps_the_parents_of_the_pinned_codes(self) -> None:
    assert port_category_for("expense.software.saas") == "expense.software"
    assert port_category_for("expense.equipment.hardware") == "expense.equipment"
    assert port_category_for("expense.travel.meals") == "expense.travel"
    assert port_category_for("expense.fees.collection") == "expense.fees"

  def test_files_every_code_under_a_key_of_the_ports_closed_list(self) -> None:
    port_keys = {c.key for c in BUSINESS_EVENT_CATEGORIES}
    assert set(PURCHASE_CATEGORY_GROUPS) <= port_keys
    for code in PURCHASE_CATEGORY_CODES:
      assert port_category_for(code) in port_keys, code


@pytest.mark.parametrize("locale", ["sv", "en"])
class TestNames:
  def test_has_a_name_for_every_group_and_category_and_nothing_else(self, locale: str) -> None:
    names = names_in_messages(locale)
    assert sorted(names) == ["categories", "groups"]
    assert sorted(leaf_keys(names["groups"])) == sorted(PURCHASE_CATEGORY_GROUPS)
    assert sorted(leaf_keys(names["categories"])) == sorted(PURCHASE_CATEGORY_CODES)
    keys = [*map(purchase_category_group_name_key, PURCHASE_CATEGORY_GROUPS), *map(purchase_category_name_key, PURCHASE_CATEGORY_CODES)]
    for key in keys:
      name = name_at(names, key)
      assert isinstance(name, str) and name.strip(), key
      assert not re.search(r"[\u2013\u2014]", name), key

  def test_the_api_serves_the_names_of_the_messages(self, locale: Any) -> None:
    messages, served = names_in_messages(locale), load_purchase_category_names(locale)
    for group in PURCHASE_CATEGORY_GROUPS:
      assert served.group(group) == name_at(messages, purchase_category_group_name_key(group))
    for code in PURCHASE_CATEGORY_CODES:
      assert served.category(code) == name_at(messages, purchase_category_name_key(code))
    unknown: Any = "expense.nope"
    assert (served.group(unknown), served.category(unknown)) == ("expense.nope", "expense.nope")


class TestSePurchaseCategoryAccounts:
  def test_maps_every_category_to_bas_accounts_that_exist_in_the_2026_chart(self) -> None:
    bas = {a["account_number"]: a for a in BAS_REFERENCE}
    for code in PURCHASE_CATEGORY_CODES:
      accounts = SE_PURCHASE_CATEGORY_ACCOUNTS[code]
      assert accounts, code
      assert len(set(accounts)) == len(accounts), code
      for account in accounts:
        assert re.fullmatch(r"\d{4}", account)
        # A purchase lands on a cost account or, when it is capitalised, an asset.
        assert bas[account]["account_type"] in ("expense", "asset"), f"{code} -> {account}"

  def test_maps_nothing_the_taxonomy_does_not_define(self) -> None:
    assert sorted(SE_PURCHASE_CATEGORY_ACCOUNTS) == sorted(PURCHASE_CATEGORY_CODES)

  def test_leaves_out_the_reverse_charge_basis_accounts_for_services(self) -> None:
    basis = {"4425", "4426", "4427", "4531", "4532", "4533", "4535", "4536", "4537", "4598"}
    for code in PURCHASE_CATEGORY_CODES:
      assert basis.isdisjoint(SE_PURCHASE_CATEGORY_ACCOUNTS[code]), code

  def test_reverse_maps_every_listed_account_back_to_its_categories(self) -> None:
    for code in PURCHASE_CATEGORY_CODES:
      for account in SE_PURCHASE_CATEGORY_ACCOUNTS[code]:
        assert code in se_purchase_categories_for_account(account)

  def test_reads_an_account_owned_by_one_category_as_that_category_alone(self) -> None:
    assert se_purchase_categories_for_account("5611") == ("expense.vehicle.fuel",)
    assert se_purchase_categories_for_account("6530") == ("expense.professional_services.accounting",)
    assert se_purchase_categories_for_account("6212") == ("expense.telecom.mobile",)
    assert se_purchase_categories_for_account("5010") == ("expense.premises.rent",)

  def test_reads_a_shared_account_as_candidates_never_one_answer(self) -> None:
    assert {"expense.equipment.hardware", "expense.equipment.furniture", "expense.equipment.tools"} <= set(se_purchase_categories_for_account("5410"))
    assert se_purchase_categories_for_account("5420") == ("expense.software.saas", "expense.software.licence")
    assert len(se_purchase_categories_for_account("5810")) > 1

  def test_reads_a_company_sub_account_like_its_bas_main_account(self) -> None:
    assert se_purchase_categories_for_account("5421") == se_purchase_categories_for_account("5420")
    assert se_purchase_categories_for_account("6114") == ("expense.office.supplies",)

  def test_says_nothing_for_an_account_it_does_not_know_or_that_is_no_account(self) -> None:
    for account in ("1930", "6990", "", "54200", "abcd"):
      assert se_purchase_categories_for_account(account) == (), account

  def test_serves_the_pack_shape_the_country_neutral_proposal_takes(self) -> None:
    assert SE_PURCHASE_CATEGORY_PACK.country == "SE"
    assert SE_PURCHASE_CATEGORY_PACK.accounts_for("expense.software.saas")[0] == "5420"
    assert SE_PURCHASE_CATEGORY_PACK.categories_for("5611") == ("expense.vehicle.fuel",)
