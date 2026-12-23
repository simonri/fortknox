"""The box of a reverse-charge purchase (port of src/lib/vat/__tests__/reverse-charge-box.test.ts, ported ahead by
banking.delta.17). The account and ruta assertions run the real basis-pair builder and the declaration's account map."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.vat_entries import generate_reverse_charge_purchase_lines, reverse_charge_kind_ruta
from api.vat.moms_box_mapping import get_box_for_account
from api.vat.reverse_charge_box import (
  FOREIGN_SELLER_VAT_FLAG,
  purchase_seller_region,
  reverse_charge_box_ask,
  reverse_charge_box_for,
  seller_charged_vat,
  seller_vat_on_reverse_charge,
  seller_vat_refusal_message,
)

EU_SELLER = {"vatNumber": "DE123456789", "address": "Musterstrasse 1, 10115 Berlin, Germany"}
US_SELLER = {"vatNumber": None, "address": "1 Example Ave, Austin, TX 78701"}
SWEDISH_SELLER = {"orgNumber": "556677-8899", "address": "Storgatan 1, 111 22 Stockholm"}
# A Swedish VAT number beside an address abroad: the person says where the seller is established (ML 2023:200 16 kap. 4 §).
ABROAD = {"vatNumber": "SE502012345601", "address": "1 Main St, Austin, Texas 78701, United States"}


def basis_account(kind: Any) -> str | None:
  return next(
    (ln["account_number"] for ln in generate_reverse_charge_purchase_lines(base=1000, kind=kind) if re.match(r"45[13]", ln["account_number"])), None
  )


class TestReverseChargeBoxFor:
  @pytest.mark.parametrize(
    ("seller", "category", "kind", "ruta", "account"),
    [
      (EU_SELLER, "expense_software", "eu_services", "21", "4535"),
      (US_SELLER, "expense_software", "non_eu_services", "22", "4531"),
      (EU_SELLER, "expense_equipment", "eu_goods", "20", "4515"),
    ],
  )
  def test_books_the_purchase_in_its_box(self, seller: dict, category: str, kind: str, ruta: str, account: str):
    box = reverse_charge_box_for(purchase_seller_region(seller), category)
    assert box == {"ok": True, "kind": kind}
    assert reverse_charge_kind_ruta(box["kind"]) == f"ruta{ruta}"
    assert basis_account(box["kind"]) == account
    assert get_box_for_account(account) == ruta

  def test_leaves_out_a_purchase_whose_seller_country_cannot_be_read(self):
    box = reverse_charge_box_for(purchase_seller_region({"vatNumber": None, "address": None}), "expense_software")
    assert box["ok"] is False
    assert box["reason"] == "seller_country_unknown"
    assert "land går inte att läsa" in box["messageSv"]

  def test_leaves_out_goods_from_outside_the_eu(self):
    assert reverse_charge_box_for("non_eu", "expense_consumables")["reason"] == "goods_from_outside_eu"

  def test_leaves_out_a_swedish_seller(self):
    assert reverse_charge_box_for(purchase_seller_region(SWEDISH_SELLER), "expense_professional_services")["reason"] == "seller_in_sweden"

  @pytest.mark.parametrize("category", ["expense_other", "expense_office", "expense_travel", "expense_representation", "expense_bank_fees"])
  def test_leaves_out_a_category_that_does_not_say_goods_or_service(self, category: str):
    assert reverse_charge_box_for("eu", category)["reason"] == "purchase_kind_unknown"


class TestPurchaseSellerRegion:
  def test_reads_the_document_first(self):
    assert purchase_seller_region(EU_SELLER, "non_eu_business") == "eu"

  def test_falls_back_to_a_supplier_card_that_says_abroad(self):
    assert purchase_seller_region({"vatNumber": None}, "non_eu_business") == "non_eu"
    assert purchase_seller_region(None, "eu_business") == "eu"

  def test_does_not_take_a_cards_default_swedish_business_as_evidence(self):
    assert purchase_seller_region({"vatNumber": None}, "swedish_business") is None
    assert purchase_seller_region(None, None) is None


def test_the_ask_names_the_reason_and_the_values_of_the_doors_parameter_in_both_languages():
  v1 = reverse_charge_box_ask("seller_country_unknown", "reverse_charge_kind")
  assert "säljarens land" in v1["sv"]
  assert re.search(r'reverse_charge_kind "eu_services" .*ruta 21.*"non_eu_services" .*ruta 22.*"eu_goods" .*ruta 20', v1["sv"])
  assert "seller's country" in v1["en"]
  mcp = reverse_charge_box_ask("purchase_kind_unknown", "vat_treatment")
  assert 'vat_treatment "reverse_charge_eu_services" (ruta 21)' in mcp["sv"]
  assert "reverse_charge_kind" not in mcp["sv"]


def test_seller_charged_vat_sums_the_charged_groups_else_the_total_else_0():
  assert seller_charged_vat({"vatBreakdown": [{"amount": 10}, {"amount": 2.5}, {"amount": 0}], "totals": {"vatAmount": 99}}) == 12.5
  assert seller_charged_vat({"vatBreakdown": [], "totals": {"vatAmount": 25}}) == 25
  assert seller_charged_vat({"totals": {"vatAmount": 0}}) == 0
  assert seller_charged_vat({"totals": {"vatAmount": -5}}) == 0
  assert seller_charged_vat(None) == 0


class TestSellerVatOnReverseCharge:
  def test_is_a_plain_reverse_charge_when_the_underlag_shows_no_charge(self):
    assert seller_vat_on_reverse_charge(seller_vat=0, confirmed_foreign=False) == {"verdict": "no_seller_vat"}
    assert seller_vat_on_reverse_charge(seller_vat=None, confirmed_foreign=True) == {"verdict": "no_seller_vat"}

  def test_refuses_a_charge_nobody_has_stated_to_be_foreign(self):
    assert seller_vat_on_reverse_charge(seller_vat=21, total=121, confirmed_foreign=False) == {
      "verdict": "refused",
      "reason": "not_confirmed",
      "addressCountry": None,
    }

  def test_allows_a_charge_stated_to_be_foreign_at_a_rate_that_is_not_the_swedish_one(self):
    assert seller_vat_on_reverse_charge(seller_vat=21, total=121, seller={"vatNumber": "NL123456789B01"}, confirmed_foreign=True) == {
      "verdict": "confirmed",
      "couldBeSwedishVat": False,
    }

  @pytest.mark.parametrize("total", [125, None])
  def test_cannot_rule_swedish_vat_out_at_25_percent_or_without_a_total(self, total: int | None):
    assert seller_vat_on_reverse_charge(seller_vat=25, total=total, confirmed_foreign=True) == {"verdict": "confirmed", "couldBeSwedishVat": True}

  @pytest.mark.parametrize("confirmed_foreign", [True, False])
  def test_refuses_a_seller_the_document_names_as_swedish(self, confirmed_foreign: bool):
    seller = {"vatNumber": "SE556677889901"}
    assert seller_vat_on_reverse_charge(seller_vat=25, total=125, seller=seller, confirmed_foreign=confirmed_foreign) == {
      "verdict": "refused",
      "reason": "seller_vat_swedish",
      "source": "vat_number",
    }

  def test_asks_about_a_swedish_vat_number_beside_an_address_abroad(self):
    assert seller_vat_on_reverse_charge(seller_vat=25, total=125, seller=ABROAD, confirmed_foreign=False) == {
      "verdict": "refused",
      "reason": "not_confirmed",
      "addressCountry": "US",
    }

  def test_books_it_on_the_persons_word_without_the_warning(self):
    assert seller_vat_on_reverse_charge(seller_vat=25, total=125, seller=ABROAD, confirmed_foreign=True) == {
      "verdict": "confirmed",
      "couldBeSwedishVat": False,
    }

  def test_words_the_question_for_a_swedish_vat_number_abroad(self):
    ask = seller_vat_refusal_message("not_confirmed", "13.06 USD", "SG")
    for text in ask.values():
      assert f"{FOREIGN_SELLER_VAT_FLAG}=true" in text
      assert "Singapore" in text
    assert "13.06 USD" in ask["sv"]
    assert "inte etablerad i Sverige" in ask["sv"]
    assert "not established in Sweden" in ask["en"]
    assert "utländsk moms" not in ask["sv"]

  def test_leaves_the_box_unread_for_a_swedish_vat_number_abroad_unless_the_card_says_abroad(self):
    assert purchase_seller_region(ABROAD) is None
    assert purchase_seller_region(ABROAD, "non_eu_business") == "non_eu"

  def test_boxes_no_goods_sold_under_a_swedish_vat_number_abroad(self):
    luxembourg = {"vatNumber": "SE502012345601", "address": "38 Example Avenue, L-1855 Luxembourg"}
    for category in ("expense_equipment", "expense_consumables"):
      for region in ("eu", "non_eu", None):
        box = reverse_charge_box_for(region, category, [{}, luxembourg])
        assert box["ok"] is False
        assert box["reason"] == "goods_under_swedish_vat_number"
        assert re.search(r"ruta 20\).*säljaren normalt tar ut svensk moms.*ruta 23 gäller bara vissa varor", box["messageSv"])
    # A service from the same seller keeps its region, and goods from another state's number box in ruta 20.
    assert reverse_charge_box_for("eu", "expense_software", [luxembourg]) == {"ok": True, "kind": "eu_services"}
    assert reverse_charge_box_for("eu", "expense_equipment", [EU_SELLER, None]) == {"ok": True, "kind": "eu_goods"}
    assert reverse_charge_box_for(purchase_seller_region(None, "eu_business"), "expense_equipment", [None]) == {"ok": True, "kind": "eu_goods"}

  def test_asks_for_the_box_of_such_goods_naming_ruta_23_only_for_certain_goods(self):
    ask = reverse_charge_box_ask("goods_under_swedish_vat_number", "reverse_charge_kind")
    assert re.search(r"svenskt momsnummer med adress utomlands.*normalt tar ut svensk moms.*ruta 23 gäller bara vissa varor", ask["sv"])
    assert re.search(r"Swedish VAT number beside an address abroad.*normally charges Swedish VAT.*box 23 covers only certain goods", ask["en"])

  def test_words_each_refusal_in_both_locales(self):
    ask = seller_vat_refusal_message("not_confirmed", "21 EUR")
    assert f"{FOREIGN_SELLER_VAT_FLAG}=true" in ask["sv"]
    assert f"{FOREIGN_SELLER_VAT_FLAG}=true" in ask["en"]
    assert "21 EUR" in ask["sv"]
    swedish = seller_vat_refusal_message("seller_vat_swedish", "25 SEK")
    assert "svensk moms" in swedish["sv"]
    assert "Swedish VAT" in swedish["en"]

  @pytest.mark.parametrize(("kind", "ruta"), [("eu_services", "21"), ("non_eu_services", "22"), ("eu_goods", "20")])
  def test_puts_the_whole_amount_paid_in_the_box_of_the_purchase(self, kind: Any, ruta: str):
    # Paid 121: a price of 100 and 21 foreign VAT. The basis is 121, never 100.
    lines = generate_reverse_charge_purchase_lines(base=121, kind=kind)
    assert next(ln for ln in lines if ln["debit_amount"] > 0 and get_box_for_account(ln["account_number"]) == ruta)["debit_amount"] == 121
    by_account = {ln["account_number"]: ln for ln in lines}
    assert by_account["2614"]["credit_amount"] == Decimal("30.25")
    assert by_account["2645"]["debit_amount"] == Decimal("30.25")
    assert "2641" not in by_account
