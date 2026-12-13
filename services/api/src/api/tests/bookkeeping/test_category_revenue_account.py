"""Port of src/lib/bookkeeping/__tests__/category-revenue-account.test.ts (6 cases, 11 runs).

A sale's treatment, legal form and goods-or-services nature pick one revenue account, so it lands in the right ruta
whichever door booked it: a category booking of a bank row asks get_revenue_account as an invoice does. Goods belong
in ruta 35 and 36, services in 39 and 40 (swedish-vat §7).

getBoxForAccount is lib/vat/moms-box-mapping.ts (vat.api.01, not ported yet): each it.each row's account is checked
here and its ruta in a sibling case that is needs_stub on it."""

import importlib
from typing import Any

import pytest
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.service import get_revenue_account
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.port_manifest import behind_pin

# The goods accounts and the momsfri account per legal form are category-mapping.ts at f55bc8614 (bookkeeping.delta.18);
# getRevenueAccount's goods option is invoice-accounts.ts at f55bc8614 (bookkeeping.delta.20). A case that needs both
# carries both marks and waits for both owners.
CATEGORY_HEAD = behind_pin("files", "src/lib/bookkeeping/category-mapping.ts", "a category sale books getRevenueAccount's account")
INVOICE_ACCOUNTS_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-accounts.ts", "getRevenueAccount's goods option")
BOX_FOR_ACCOUNT = "api.vat.moms_box_mapping.get_box_for_account (src/lib/vat/moms-box-mapping.ts, vat.api.01)"


@pytest.fixture(autouse=True)
def _owner_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)


def credit_on(category: str, treatment: str, form: str = "aktiebolag") -> str:
  return build_mapping_result_from_category(category, make_transaction(amount=1250), True, form, treatment)["credit_account"]  # type: ignore[arg-type]


def _box_for_account(account: str) -> Any:
  return importlib.import_module("api.vat.moms_box_mapping").get_box_for_account(account)


GOODS = [("export", "3105", "36"), ("reverse_charge", "3108", "35")]
SERVICES = [("export", "3305", "40"), ("reverse_charge", "3308", "39")]


class TestTheRevenueAccountOfACategorySale:
  @pytest.mark.parametrize(("treatment", "account", "ruta"), GOODS)
  @CATEGORY_HEAD
  @INVOICE_ACCOUNTS_HEAD
  def test_goods_book_the_goods_account(self, treatment: str, account: str, ruta: str) -> None:
    assert credit_on("income_products", treatment) == account

  @pytest.mark.parametrize(("treatment", "account", "ruta"), GOODS)
  @pytest.mark.needs_stub(BOX_FOR_ACCOUNT)
  def test_goods_book_the_goods_account_ruta(self, treatment: str, account: str, ruta: str) -> None:
    assert _box_for_account(account) == ruta

  @pytest.mark.parametrize(("treatment", "account", "ruta"), SERVICES)
  def test_services_book_the_services_account(self, treatment: str, account: str, ruta: str) -> None:
    assert credit_on("income_services", treatment) == account

  @pytest.mark.parametrize(("treatment", "account", "ruta"), SERVICES)
  @pytest.mark.needs_stub(BOX_FOR_ACCOUNT)
  def test_services_book_the_services_account_ruta(self, treatment: str, account: str, ruta: str) -> None:
    assert _box_for_account(account) == ruta

  @pytest.mark.parametrize("form", ["aktiebolag", "ekonomisk_forening", "enskild_firma", "ideell_forening"])
  @CATEGORY_HEAD
  @INVOICE_ACCOUNTS_HEAD
  def test_every_treatment_books_the_account_an_invoice_books(self, form: str) -> None:
    for treatment in ("standard_25", "reduced_12", "reduced_6", "exempt", "export", "reverse_charge"):
      assert credit_on("income_services", treatment, form) == get_revenue_account(treatment, form)
      assert credit_on("income_products", treatment, form) == get_revenue_account(treatment, form, goods=True)  # type: ignore[call-arg]

  @CATEGORY_HEAD
  def test_a_momsfri_sale_books_the_legal_forms_own_account(self) -> None:
    assert credit_on("income_services", "exempt", "aktiebolag") == "3004"
    assert credit_on("income_services", "exempt", "enskild_firma") == "3100"

  def test_no_stated_treatment_books_the_default_rates_account(self) -> None:
    tx = make_transaction(amount=1250)
    assert build_mapping_result_from_category("income_products", tx, True, "aktiebolag")["credit_account"] == "3001"

  def test_income_other_stays_on_3999_other_operating_income_is_not_nettoomsattning(self) -> None:
    tx = make_transaction(amount=1250)
    assert build_mapping_result_from_category("income_other", tx, True, "aktiebolag", "exempt")["credit_account"] == "3999"
    assert build_mapping_result_from_category("income_other", tx, True, "aktiebolag", "standard_25")["credit_account"] == "3999"
